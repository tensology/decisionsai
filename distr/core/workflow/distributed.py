"""Coordinator-owned Relay shards. Workers only see their own grant over a private pipe."""
from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import time
import uuid
from copy import copy
from pathlib import Path

from .durable_scheduler import input_version


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


SYSTEMS = {"mac": "darwin-", "linux": "linux-", "linux-vm": "linux-"}
IMAGE = "node@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400"
MAX_BYTES = 128000


class WorkerClient:
    """Identity comes from the coordinator-selected transport, never a JSON field."""

    def __init__(self, machine, *, inference=False):
        if machine not in SYSTEMS:
            raise ValueError("unregistered machine")
        self.machine = machine
        self.session = uuid.uuid4().hex
        self.container = None
        self.proc = None
        self.buffer = b""
        source = Path(__file__).with_name("relay_worker.cjs").read_text()
        node = ["node", "--max-old-space-size=96", "-e", source, "--"]
        if inference:
            node.append("--inference")
        if machine == "linux":
            self.command = ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
                            "-oForwardAgent=no", "-oClearAllForwardings=yes", "-oConnectTimeout=5",
                            "linux", shlex.join(["env", "-u", "NODE_OPTIONS", *node])]
        elif machine == "linux-vm":
            self.container = "relay-" + self.session
            self.docker = ["docker", "--context", "desktop-linux"]
            self.command = [*self.docker, "run", "--rm", "--pull=never", "--name", self.container,
                            "-i", "--network=none", "--read-only", "--cap-drop=ALL", "--user=node",
                            "--pids-limit=32", "--memory=256m", "--cpus=1", IMAGE, *node]
        else:
            node[0] = shutil.which("node") or "node"
            self.command = node

    def start(self):
        self.proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, start_new_session=True,
                                     env={"PATH": os.defpath} if self.machine == "mac" else None,
                                     cwd="/")
        return self.read(12)

    def send(self, message):
        self.proc.stdin.write((canonical(message) + "\n").encode())
        self.proc.stdin.flush()

    def read(self, timeout, cancelled=None):
        end = time.monotonic() + timeout
        with selectors.DefaultSelector() as selector:
            selector.register(self.proc.stdout, selectors.EVENT_READ)
            while b"\n" not in self.buffer:
                if cancelled and cancelled.is_set():
                    raise InterruptedError("cancelled")
                if time.monotonic() >= end:
                    raise TimeoutError("worker deadline")
                if selector.select(0.1):
                    part = os.read(self.proc.stdout.fileno(), 65536)
                    if not part:
                        raise ConnectionError("worker disconnected")
                    self.buffer += part
                    if len(self.buffer) > MAX_BYTES * 7:
                        raise ValueError("oversized worker frame")
        line, self.buffer = self.buffer.split(b"\n", 1)
        return json.loads(line)

    def close(self):
        if not self.proc or self.proc.stdout.closed:
            return
        try:
            self.proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait()
        self.proc.stdout.close()
        if self.container:
            subprocess.run([*self.docker, "rm", "-f", self.container], capture_output=True, timeout=15)


class DistributedRelay:
    """Only the Mac coordinator writes to the scheduler DB. No background daemon."""

    def __init__(self, scheduler, token, *, machines=("mac",), enabled=False, ttl=30):
        if not set(machines) <= SYSTEMS.keys() or not 0 < ttl <= 45:
            raise ValueError("invalid machine or lease")
        self.scheduler, self.token, self.ttl = scheduler, token, ttl
        self.repo = scheduler.repo
        self.hosts = set(machines) & set(token["spec"].get("worker_hosts", ["mac"]))
        self.enabled = enabled
        self.clients = {}
        with scheduler._transaction() as (_, _, db):
            db.execute("""CREATE TABLE IF NOT EXISTS relay_nodes (
                repo TEXT, host TEXT, draining INTEGER DEFAULT 0, PRIMARY KEY(repo,host))""")
            db.execute("""CREATE TABLE IF NOT EXISTS relay_pulls (
                repo TEXT, session TEXT PRIMARY KEY, host TEXT, heartbeat REAL, profile TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS relay_shards (
                repo TEXT, ticket TEXT, parent TEXT, shard TEXT, revision TEXT, generation INTEGER,
                session TEXT, host TEXT, expires REAL, status TEXT, grant TEXT, result TEXT,
                PRIMARY KEY(repo,ticket,shard,generation))""")
            db.execute("""CREATE TABLE IF NOT EXISTS relay_remote_pause (repo TEXT PRIMARY KEY)""")

    def _check_impact(self):
        # Swarm threads cannot share the coordinator's SQLite connection.
        # Refresh outside the scheduling write lock, including when both use one DB.
        impact = self.token.get("impact")
        if not impact:
            return
        from distr.core.codegraph.project_graph import ProjectGraph
        from distr.core.codegraph.store import GraphStore

        original = self.scheduler.graph
        if original is None:
            raise ValueError("missing project graph")
        with GraphStore(original.store.path) as store:
            reader = copy(self.scheduler)
            reader.graph = ProjectGraph(original.root, original.project, store, loader=original.loader)
            current = reader._impact(self.token["spec"])
            if current["revision"] != impact["revision"] or current["requires_review"]:
                raise ValueError("changed project impact")

    def _guard(self, jobs, now, db):
        job = jobs.get(self.token["ticket_id"])
        if (not self.enabled or not job or job["state"] != "running" or job.get("manual")
                or any(job.get(k) != self.token.get(k) for k in ("attempt", "generation", "version", "spec", "impact"))
                or db.execute("SELECT 1 FROM relay_paused_v1 WHERE repo=?", (self.repo,)).fetchone()
                or input_version(self.scheduler.root, job["spec"]) != job["version"]):
            raise ValueError("disabled, paused or stale parent attempt")
        db.execute("UPDATE relay_shards SET status='expired' WHERE repo=? AND status='running' AND expires<=?",
                   (self.repo, now))
        db.execute("DELETE FROM relay_pulls WHERE heartbeat<=?", (now - 60,))
        return job

    def register(self, client, profile):
        host = client.machine
        if host not in self.hosts or not self.enabled:
            raise PermissionError("worker not registered for this ticket")
        if (profile.get("request") != "pull" or not profile["env"].startswith(SYSTEMS[host])
                or not profile["runtime"] or not isinstance(profile["models"], dict)
                or not all(type(profile[k]) is int and 0 <= profile[k] for k in ("slots", "memory", "queue"))):
            raise ValueError("incompatible environment or invalid pull")
        with self.scheduler._transaction() as (jobs, now, db):
            self._guard(jobs, now, db)
            db.execute("INSERT OR IGNORE INTO relay_nodes(repo,host) VALUES (?,?)", (self.repo, host))
            db.execute("INSERT INTO relay_pulls VALUES (?,?,?,?,?)",
                       (self.repo, client.session, host, now, canonical(profile)))
        self.clients[client.session] = client

    def disconnect(self, client):
        with self.scheduler._transaction() as (_, _, db):
            db.execute("DELETE FROM relay_pulls WHERE repo=? AND session=?", (self.repo, client.session))
            db.execute("""UPDATE relay_shards SET status='disconnected'
                          WHERE repo=? AND session=? AND status='running'""", (self.repo, client.session))
        self.clients.pop(client.session, None)

    def drain(self, machine, draining=True):
        with self.scheduler._transaction() as (_, _, db):
            db.execute("INSERT OR REPLACE INTO relay_nodes VALUES (?,?,?)", (self.repo, machine, int(draining)))

    def remote_enabled(self, enabled):
        with self.scheduler._transaction() as (_, _, db):
            if enabled:
                db.execute("DELETE FROM relay_remote_pause WHERE repo=?", (self.repo,))
            else:
                db.execute("INSERT OR IGNORE INTO relay_remote_pause VALUES (?)", (self.repo,))
                db.execute("""UPDATE relay_shards SET status='revoked' WHERE repo=?
                              AND host!='mac' AND status='running'""", (self.repo,))

    def _match(self, db, now, task, sessions):
        options = []
        reasons = {}
        paused = db.execute("SELECT 1 FROM relay_remote_pause WHERE repo=?", (self.repo,)).fetchone()
        for host in sorted(self.hosts & set(task["hosts"])):
            reasons[host] = "hardware unavailable"
            if paused and host != "mac":
                reasons[host] = "remote grants disabled"
                continue
            used = db.execute("""SELECT count(*) FROM relay_shards WHERE repo=? AND host=?
                                 AND status='running'""", (self.repo, host)).fetchone()[0]
            for sid, heartbeat, raw, draining in db.execute("""SELECT session,heartbeat,profile,draining
                    FROM relay_pulls JOIN relay_nodes USING(repo,host) WHERE repo=? AND host=?""", (self.repo, host)):
                if sid not in self.clients or (sessions is not None and sid not in sessions) or now - heartbeat >= 60:
                    continue
                p = json.loads(raw)
                slots = p["slots"] - int(host == "mac") - used
                if draining:
                    reasons[host] = "draining"
                elif task.get("environments") and p["env"] not in task["environments"]:
                    reasons[host] = "incompatible environment"
                elif p["models"].get(task["model"]) != task["version"]:
                    reasons[host] = "model version unavailable"
                elif slots < 1 or p["memory"] < task.get("memory", 32):
                    reasons[host] = "insufficient capacity"
                elif db.execute("SELECT 1 FROM relay_shards WHERE session=?", (sid,)).fetchone():
                    reasons[host] = "pull already consumed"
                else:
                    score = (p["queue"] / slots, task["model"] not in p["loaded"], -slots, host == "mac", sid)
                    options.append((score, sid, dict(p, heartbeat=heartbeat)))
        if not options:
            raise ValueError(canonical(reasons) if reasons else "restricted host unavailable")
        _, sid, profile = min(options)
        return self.clients[sid], profile

    def _identity(self, task):
        from distr.core.trust.blind_verifier import _SECRET_LEAK_RE
        from distr.core.trust.taint_gate import _SENSITIVE_PATH_RE

        op = task["operation"]
        if op not in {"trim-whitespace", "json-test", "local-inference"}:
            raise ValueError("operation not allowed")
        if (not task["shard"] or not isinstance(task["text"], str) or not task["version"]
                or (op != "local-inference" and (task["model"], task["version"]) != ("builtin", "v1"))
                or (op == "local-inference" and task["model"] == "builtin")):
            raise ValueError("invalid worker contract")
        data = {"text": task["text"]}
        if op == "json-test":
            if not isinstance(task["field"], str):
                raise ValueError("expected a JSON field name")
            data["field"] = task["field"]
        if (_SECRET_LEAK_RE.search(task["text"]) or _SENSITIVE_PATH_RE.search(task["shard"])
                or any(_SENSITIVE_PATH_RE.search(path) for path in task.get("owned_paths", ()))
                or re.search(r"(?i)(?:password|api[_-]?key|secret|access_token|authorization)[\"']?\s*[:=]\s*\S+",
                             task["text"])):
            raise ValueError("sensitive worker input")
        payload = canonical(data)
        if len(payload.encode()) > MAX_BYTES:
            raise ValueError("input too large")
        revision = sha(canonical([self.token["version"], self.token["spec"], task]))
        return (self.repo, self.token["ticket_id"], task["shard"]), revision, payload

    def grant(self, task, *, sessions=None, checkpoint_only=False):
        key, revision, payload = self._identity(task)
        self._check_impact()
        with self.scheduler._transaction() as (jobs, now, db):
            parent = self._guard(jobs, now, db)
            history = db.execute("""SELECT revision,generation,status,result,parent,host FROM relay_shards
                WHERE repo=? AND ticket=? AND shard=? ORDER BY generation DESC""", key).fetchall()
            for rev, gen, state, result, attempt, host in history:
                if state == "running" and attempt == parent["attempt"]:
                    raise ValueError("shard already running")
                if state == "completed" and rev == revision and host in self.hosts:
                    artifact = json.loads(result)
                    if sha(artifact["output"]) != artifact["digest"]:
                        raise ValueError("corrupt checkpoint")
                    return None, artifact
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='relay_calls'").fetchone():
                attempts = {parent["attempt"], *(r[4] for r in history)}
                for quote, in db.execute("SELECT quote FROM relay_calls WHERE settled IS NULL AND maximum>0"):
                    q = json.loads(quote)
                    if q.get("attempt") in attempts and q.get("reason") != "mandatory verification":
                        raise ValueError("reconcile unresolved provider charge")
            if checkpoint_only:
                return None, None
            client, p = self._match(db, now, task, sessions)
            expires = min(now + self.ttl, parent["expires"])
            generation = history[0][1] + 1 if history else 1
            grant = dict(attempt=uuid.uuid4().hex, generation=generation,
                         claim_generation=parent["generation"], expires=expires, revision=revision,
                         operations=[task["operation"]], input_digest=sha(payload),
                         model=task["model"], version=task["version"], env=p["env"], runtime=p["runtime"],
                         limits=dict(bytes=MAX_BYTES, seconds=expires-now, tokens=512, slots=1),
                         destination="coordinator:stdio/" + client.session)
            db.execute("INSERT INTO relay_shards VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                       (self.repo, key[1], parent["attempt"], key[2], revision, generation, client.session,
                        client.machine, expires, "running", canonical(dict(grant, capacity={
                            k: p[k] for k in ("slots", "queue", "memory", "heartbeat")}))))
            return client, dict(grant, input=payload)

    def accept(self, client, task, reply):
        key, revision, payload = self._identity(task)
        self._check_impact()
        with self.scheduler._transaction() as (jobs, now, db):
            parent = self._guard(jobs, now, db)
            row = db.execute("""SELECT session,host,grant,status,parent,revision FROM relay_shards
                WHERE repo=? AND ticket=? AND shard=? ORDER BY generation DESC LIMIT 1""", key).fetchone()
            if (not row or self.clients.get(client.session) is not client or row[0] != client.session
                    or row[1] != client.machine or row[3:] != ("running", parent["attempt"], revision)):
                raise ValueError("unregistered, duplicate or obsolete generation")
            grant = json.loads(row[2])
            if grant["expires"] <= now or any(reply.get(k) != grant[k] for k in (
                    "attempt", "generation", "env", "runtime", "model", "version", "input_digest", "destination")):
                raise ValueError("expired or mismatched evidence")
            output = reply["output"]
            if (not isinstance(output, str) or len(output.encode()) > MAX_BYTES or sha(output) != reply["digest"]
                    or sha(payload) != grant["input_digest"]):
                raise ValueError("incorrect artifact digest")
            if task["operation"] == "trim-whitespace":
                expected = re.sub(r"[ \t]+(?=\r?\n|$)", "", task["text"])
                if expected != output:
                    raise ValueError("local reproduction failed")
            elif task["operation"] == "json-test":
                value = json.loads(task["text"])
                if not isinstance(value, dict) or output != canonical(task["field"] in value):
                    raise ValueError("incorrect test output")
            elif not output.strip():
                raise ValueError("empty inference")
            artifact = dict(output=output, digest=reply["digest"], machine=client.machine,
                            **grant, verified=False)
            db.execute("""UPDATE relay_shards SET status='completed',result=?
                WHERE repo=? AND ticket=? AND shard=? AND generation=?""",
                (canonical(artifact), *key, grant["generation"]))
        return artifact

    def history(self):
        with self.scheduler._transaction() as (_, _, db):
            rows = db.execute("""SELECT shard,host,parent,status,grant,result FROM relay_shards
                WHERE repo=? AND ticket=? ORDER BY rowid""", (self.repo, self.token["ticket_id"])).fetchall()
        return [dict(shard=shard, machine=host, parent=parent, status=status, **json.loads(grant),
                     artifact_digest=json.loads(result)["digest"] if result else None)
                for shard, host, parent, status, grant, result in rows]

    def execute(self, task, *, cancelled=None):
        """Open authenticated pull channels. Close each after commit or failure."""
        if not self.enabled:
            raise ValueError("distributed execution disabled")
        if cancelled and cancelled.is_set():
            raise InterruptedError("cancelled")
        _, checkpoint = self.grant(task, checkpoint_only=True)
        if checkpoint:
            return checkpoint
        clients = []
        try:
            for host in sorted(self.hosts & set(task["hosts"])):
                client = WorkerClient(host, inference=task["operation"] == "local-inference")
                clients.append(client)
                try:
                    self.register(client, client.start())
                except (OSError, ValueError):
                    client.close()
            while True:
                if cancelled and cancelled.is_set():
                    raise InterruptedError("cancelled")
                client, grant = self.grant(task, sessions={c.session for c in clients})
                if client is None:
                    return grant
                try:
                    client.send(grant)
                    reply = client.read(grant["limits"]["seconds"], cancelled)
                except InterruptedError:
                    raise
                except OSError:
                    self.disconnect(client)
                    client.close()
                    continue
                if cancelled and cancelled.is_set():
                    raise InterruptedError("cancelled")
                artifact = self.accept(client, task, reply)
                try:
                    client.send({"ack": grant["attempt"]})
                except OSError:
                    pass  # Receipt is durable, never rerun because the ack was lost.
                return artifact
        finally:
            for client in clients:
                if client.session in self.clients:
                    self.disconnect(client)
                client.close()

    def trim_route(self, *, cancelled=None):
        """Approved deterministic builder for Phase 3. No checkout or plan leaves the coordinator."""
        from .execution_router import RelayRoute

        def invoke(request, *, model, destination, **limits):
            edits = {}
            for name, text in request["files"].items():
                if text is None:
                    continue
                task = dict(shard=request["shard"]["worker_id"] + "/" + name,
                            operation="trim-whitespace", model="builtin", version="v1",
                            hosts=sorted(self.hosts), text=text)
                try:
                    result = self.execute(task, cancelled=cancelled)
                except (OSError, ValueError) as exc:
                    return dict(ok=False, retryable=False, error=str(exc), actual_model=model,
                                destination=destination, output_tokens=0, cost_microusd=0)
                if result["output"] != text:
                    edits[name] = result["output"]
            return dict(ok=True, actual_model=model, destination=destination, output_tokens=0,
                        cost_microusd=0, edits=edits)

        return RelayRoute("trim-whitespace", "private-workers", "tool", "trim-whitespace",
                          "builtin-v1", 0, 1, invoke, 0)
