"""Candidate-only milestone coordinator. All hooks are trusted project services.

No commands, model permissions, reviewer identities or deployment hooks are
accepted from plan text. The project DB is authoritative and lives on one host.
"""
import fcntl
import json
import math
import subprocess
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, replace

from distr.core.state_store import cas
from distr.core.trust.independent import VerificationGate, digest, evaluate, read_artifact, replay
from distr.core.trust.relay_budget import RelayBudget, amount
from distr.core.workflow.adaptive_relay import _checkout, _changes, _git
from distr.core.workflow.durable_scheduler import ACTIVE, conflicts
from distr.core.workflow.relay_engine import run_adaptive_relay
from distr.core.workflow.swarm_merge import apply_verified_patch


def passed(checks):
    return bool(checks) and all(c["status"] == "passed" or
        (c["status"] == "not_applicable" and c.get("decision")) for c in checks)


def reproduce(root, receipt, reviewers=None):
    """Independent replay from the approved base and content-addressed evidence."""
    proof = json.loads(read_artifact(receipt))
    if not passed(proof["checks"]):
        raise ValueError("incomplete release evidence")
    for key, row in proof["outcomes"].items():
        if row["tree"] != proof["candidate"]["tree"]:
            raise ValueError("outcome tree mismatch")
        if row.get("receipt"):
            prior = json.loads(read_artifact(row["receipt"]))
            if (prior["candidate"]["ticket_id"] != str(row["ticket_id"]) or
                    prior["candidate"]["base"] != proof["candidate"]["base"] or not passed(prior["checks"])):
                raise ValueError("unverified outcome")
        if key not in proof["candidate"]["acceptance_checks"]:
            raise ValueError("unmapped outcome")
    checks = replay(root, proof, reviewers)
    if not passed(checks):
        raise ValueError("combined replay failed")
    return checks


class MilestoneRun:
    def __init__(self, compiler, policy, workers, suites, final, *, versions, ready, authorize,
                 reviewers=None, enabled=False):
        self.compiler = compiler
        self.q = compiler.scheduler
        self.root = self.q.root
        self.policy = policy
        self.workers = {host: tuple(routes) for host, routes in workers.items()}
        self.suites, self.final = deepcopy(suites), deepcopy(final)
        self.final.setdefault("plan", {"shards": []})
        self.versions, self.ready, self.authorize = versions, ready, authorize
        self.reviewers = reviewers or {}
        self.enabled = enabled

    def _inputs(self):
        quotes = {host: [{k: v for k, v in vars(r).items() if k != "invoke"} for r in routes]
                  for host, routes in self.workers.items()}
        return digest([asdict(self.policy), quotes, self.suites, self.final, self.versions()])

    def charter(self, approver, deadline, *, allow_apply=False):
        preview = self.compiler.preview()
        return dict(project=preview["project"], repository=str(self.root), base=preview["base"],
                    workspace=preview["workspace"], approval=preview["approval"], source=preview["source_revision"],
                    outcomes={k: r["fingerprint"] for k, r in preview["outcomes"].items()},
                    models=list(self.policy.primary_models), machines=list(self.workers),
                    budget=amount(self.policy.cap_microusd), deadline=deadline, approver=approver,
                    mode="apply" if allow_apply else "candidate", inputs=self._inputs(),
                    stop=["deadline", "budget", "authority", "base", "revision", "verification"])

    def _bind(self, charter):
        if not self.enabled or not self.compiler.enabled:
            raise PermissionError("unattended milestones disabled")
        self.spec = deepcopy(charter)
        self.key = digest(self.spec)
        self.policy_run = replace(self.policy, account="milestone:" + self.key)
        self.budget = RelayBudget(self.q.db_path, self.policy_run.account, self.policy_run.cap_microusd)
        with self.budget._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS unattended_runs(
                id TEXT PRIMARY KEY, charter TEXT, plan TEXT, stamp TEXT, state TEXT, report TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS unattended_events(
                seq INTEGER PRIMARY KEY, id TEXT, at REAL, state TEXT, body TEXT)""")

    @contextmanager
    def _exclusive(self, charter):
        self._bind(charter)
        # The kernel releases this local coordinator lock even after a hard crash.
        with self.q.db_path.with_suffix(".milestone.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def _event(self, db, state, **details):
        db.execute("INSERT INTO unattended_events(id,at,state,body) VALUES (?,?,?,?)",
                   (self.key, self.q.clock(), state, json.dumps(details)))

    def _read(self):
        with self.budget._write() as db:
            row = db.execute("SELECT plan,stamp,state,report FROM unattended_runs WHERE id=?", (self.key,)).fetchone()
        if row:
            self.plan, self.stamp, self.state, self.report = json.loads(row[0]), row[1], row[2], json.loads(row[3])
        return bool(row)

    def _guard(self):
        with self.budget._write() as db:
            if db.execute("SELECT 1 FROM unattended_runs WHERE id=? AND state='frozen'", (self.key,)).fetchone():
                raise PermissionError("milestone frozen")
        if not self.enabled or not self.compiler.enabled or self.authorize(self.key, self.spec["approver"]) is not True:
            raise PermissionError("authority revoked")
        if self.q.clock() >= self.spec["deadline"]:
            raise ValueError("deadline reached")
        if self._inputs() != self.spec["inputs"] or not self.ready("verification"):
            raise ValueError("verification capacity or approved inputs changed")
        if self.spec["base"] != _git(self.root, "rev-parse", "HEAD").decode().strip():
            raise ValueError("base changed")
        if _git(self.root, "status", "--porcelain", "--untracked-files=no"):
            raise ValueError("tracked edits present")
        if self.stamp:
            current = self.compiler.preview()
            if (current["stamp"] != self.stamp or current["source_revision"] != self.spec["source"]
                    or current["changed"] or current["obsolete"]):
                raise ValueError("board or approved plan changed")

    def is_set(self):
        """AdaptiveRun polls before reserving, before sending and before staging."""
        try:
            self._guard()
            return False
        except (ValueError, PermissionError):
            return True

    def _start(self):
        c = self.spec
        self.stamp = None
        if (not c["approver"].strip() or not math.isfinite(c["deadline"]) or not c["outcomes"]
                or not c["budget"] or self.policy.comparison or self.policy.learning
                or self.policy.escalation_models or self.policy.refinement_models
                or not self.policy.verification_microusd):
            raise ValueError("invalid charter or unsupported adaptive policy")
        self._guard()
        preview = self.compiler.preview()
        if c != self.charter(c["approver"], c["deadline"], allow_apply=c["mode"] == "apply"):
            raise ValueError("charter does not match current approval")
        required = set(c["outcomes"]) | {"integration", "behaviour", "regression"}
        self._validate_suite(self.final, required)
        for key, row in preview["outcomes"].items():
            if row["state"] != "change":
                continue
            contract = row["contract"]
            self._validate_suite(self.suites[key], set(contract["acceptance_checks"]) | {"behaviour", "regression"})
            if not self._hosts(contract["complexity_kind"]):
                raise ValueError("no ready approved worker")
        def publish(db, plan, stamp):
            self.stamp = stamp
            db.execute("INSERT INTO unattended_runs VALUES (?,?,?,?,'running','{}')",
                       (self.key, json.dumps(c), json.dumps(plan), stamp))
            self._event(db, "accepted", approver=c["approver"])

        self.plan = self.compiler.approve(c["approval"], charter=self.key, on_publish=publish)
        self.state = "running"

    def _validate_suite(self, suite, required):
        cases = suite["cases"]
        names = {case["assertion"] for case in cases}
        if (not suite.get("version") or not required <= names or len(names) != len(cases)
                or required.intersection(suite.get("exclusions", {}))
                or any(not c.get("command") or not c.get("expected") or not c.get("version") for c in cases)
                or (suite.get("views") and "visual" not in self.reviewers)):
            raise ValueError("incomplete verification capacity")

    def _hosts(self, task):
        return [h for h in self.spec["machines"] if self.ready(h) and any(
            r.model in self.policy.primary_models and r.eligible(task, self.policy.destinations)
            for r in self.workers[h])]

    def _jobs(self):
        # Expired reservations are renewed as the scheduler transaction exits.
        # Copy after exit so independent work isn't mistaken for a blocked job.
        with self.q._transaction() as (jobs, _, _):
            pass
        return {k: deepcopy(j) for k, j in jobs.items() if j.get("charter") == self.key}

    def _verify(self, token, policy):
        gate = VerificationGate(self.q, policy, self.versions, enabled=True)
        history = gate.history(token["ticket_id"])
        prior = next((r for r in reversed(history) if r["evidence"]["candidate"]["attempt"] == token["attempt"]), None)
        if not prior:
            prior = gate.verify(token, reviewers=self.reviewers)
        if prior["state"] != "verified":
            self.q.release(token)
            return
        proof = gate.handoff(token, prior["id"])
        self._guard()
        def record(db):
            self._event(db, "verified", ticket=token["ticket_id"], receipt=prior["id"])
        if not self.q._finish(token, "verified", prior["id"], proof["candidate"]["touched_files"],
                              before_accept=record):
            raise ValueError("lost milestone claim")

    def _step(self, key, row, job):
        ticket = str(row["ticket_id"])
        if job["state"] == "running":
            token = {k: job.get(k) for k in ("attempt", "generation", "spec", "version", "impact")}
            token["ticket_id"] = ticket
            manifest, _ = self.budget.candidate(job["attempt"])
            self._verify(token, replace(self.policy_run, verification_suite=manifest["suite"]))
            return
        hosts = self._hosts(row["contract"]["complexity_kind"])
        if not hosts:
            raise ValueError("workers offline")
        plan, locked = self.compiler.prepare_relay(ticket, self.policy_run, lambda _: self.suites[key])
        token = self.q.take(ticket, charter=self.key)
        if not token:
            raise ValueError("claim unavailable")
        with self.budget._write() as db:
            self._event(db, "dispatch", ticket=ticket, attempt=token["attempt"], machine=hosts[0],
                        unavailable=[h for h in self.spec["machines"] if h not in hosts])
        report = run_adaptive_relay(chat_id=row["thread_id"], scheduler=self.q, token=token,
                                    plan=plan, policy=locked, routes=self.workers[hosts[0]], cancelled=self)
        if not report["ok"]:
            self.q.cancel(ticket)
            raise ValueError(report["reason"])
        self._verify(token, locked)

    def _assemble(self, outcomes):
        base = self.spec["base"]
        files, reviews, restrictions = set(), set(), set()
        suite = self.final
        with _checkout(self.root, base) as stage:
            for row in outcomes.values():
                if not row.get("receipt"):
                    continue
                proof = json.loads(read_artifact(row["receipt"]))
                item = proof["candidate"]
                if (item["base"] != base or not passed(proof["checks"]) or files.intersection(item["touched_files"])
                        or item["ticket_id"] != str(row["ticket_id"]) or item["attempt"] != row["attempt"]
                        or proof["patch"] != item["patch_sha256"]):
                    raise ValueError("incompatible candidate receipts")
                files.update(item["touched_files"])
                reviews.update(item["required_reviews"])
                restrictions.update(item["restrictions"])
                _git(stage, "apply", "--index", "-", data=read_artifact(proof["patch"]))
            touched = _changes(stage, base, files)
            patch = _git(stage, "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames", base)
            tree = _git(stage, "write-tree").decode().strip()
            for row in outcomes.values():
                row["tree"] = tree
            manifest = dict(ticket_id=self.key, approval=self.key, base=base, tree=tree,
                            suite=digest(suite), patch_sha256=cas.put_bytes(patch), touched_files=touched,
                            request=json.dumps({k: r["outcome"] for k, r in outcomes.items()}),
                            interface_contract=json.dumps({k: r["contract"]["interface_contract"]
                                for k, r in self.plan["outcomes"].items()}),
                            restrictions=sorted(restrictions), required_reviews=sorted(reviews),
                            acceptance_checks=sorted(set(outcomes) | {"integration", "behaviour", "regression"}))
            checks = evaluate(stage, manifest, patch, suite, self.reviewers)
            proof = dict(candidate=manifest, cases=cas.put_json(suite)[0], patch=manifest["patch_sha256"],
                         outcomes=outcomes, checks=checks, charter=self.spec, versions=self.versions())
            key = cas.put_json(proof)[0]
            return key, checks

    def _fence(self, reason):
        with self.q._transaction() as (jobs, _, db):
            for job in jobs.values():
                if job.get("charter") == self.key and job["state"] in ("pending", "reserved", "running"):
                    job.update(state="blocked", reason=reason, attempt=None, expires=None)
            self._event(db, "fenced", reason=reason)
        # Only unsent local verification holds are releasable. Unknown provider
        # charges stay reserved and prevent a complete receipt.
        for call in self.budget.receipt()["calls"]:
            if call["outcome"] is None and call["quote"]["reason"] == "mandatory verification":
                self.budget.settle(call["call_id"], 0, status="released")

    def _finish(self, reasons, *, frozen=False):
        jobs = self._jobs()
        outcomes = {}
        for key, row in self.plan["outcomes"].items():
            job = jobs.get(str(row["ticket_id"]), {})
            state = job.get("state", row["state"])
            if state not in ("candidate", "satisfied"):
                reasons.setdefault(key, "; ".join(row["issues"]) or job.get("reason") or "awaiting approved work")
            outcomes[key] = dict(outcome=row["outcome"], state=state, ticket_id=row["ticket_id"],
                thread=row.get("thread_id"), evidence=row.get("evidence"), dependencies=row["dependencies"],
                exclusions=row["contract"]["exclusions"], receipt=job.get("receipt"), attempt=job.get("attempt"))
        if reasons and not frozen:
            self._fence("partial handoff")
        ledger = self.budget.receipt()
        if ledger["reserved_microusd"]:
            reasons["charges"] = "settlement outstanding"
        if ledger["available_microusd"] <= 0:
            reasons["budget"] = "budget exhausted"
        receipt, checks, evidence = None, [], None
        if not reasons:
            try:
                self._guard()
                evidence, checks = self._assemble(outcomes)
                self._guard()
                if passed(checks):
                    receipt = evidence
                else:
                    reasons["final"] = "combined checks failed"
            except (ValueError, PermissionError, subprocess.SubprocessError) as exc:
                reasons["final"] = str(exc)
        state = "frozen" if frozen else "candidate" if receipt else "partial"
        with self.budget._write() as db:
            if not frozen and db.execute("SELECT 1 FROM unattended_runs WHERE id=? AND state='frozen'",
                                         (self.key,)).fetchone():
                raise PermissionError("milestone frozen")
            self._event(db, state, reasons=reasons, receipt=receipt)
            events = [dict(at=at, state=s, **json.loads(body)) for at, s, body in db.execute(
                "SELECT at,state,body FROM unattended_events WHERE id=? ORDER BY seq", (self.key,))]
            report = dict(state=state, charter=self.spec, outcomes=outcomes, decisions=reasons,
                          receipt=receipt, evidence=evidence, checks=checks, costs=ledger, events=events,
                          recovery="Rebuild from the pinned base. Reverse the recorded patch on a clean "
                                   "candidate index and compare the restored tree with the base before resuming.",
                          applied=False, deployed=False)
            if frozen and self.report.get("receipt"):
                report.update(evidence=self.report["receipt"], checks=self.report["checks"])
            db.execute("UPDATE unattended_runs SET state=?,report=? WHERE id=?", (state, json.dumps(report), self.key))
        return report

    def run(self, charter, *, steps=None):
        """Run to handoff or yield between receipts for a durable coordinator restart."""
        with self._exclusive(charter):
            if not self._read():
                self._start()
            self.report = getattr(self, "report", {})
            if self.state != "running":
                return dict(self.report, state=self.state)
            reasons = {}
            while True:
                try:
                    self._guard()
                    if self.budget.receipt()["available_microusd"] < self.policy.verification_microusd:
                        raise ValueError("budget exhausted")
                except (ValueError, PermissionError) as exc:
                    reasons["stop"] = str(exc)
                    break
                jobs = self._jobs()
                eligible = [(k, r, jobs[str(r["ticket_id"])]) for k, r in self.plan["outcomes"].items()
                            if k not in reasons and jobs.get(str(r["ticket_id"]), {}).get("state") in ("reserved", "running")]
                if not eligible:
                    break
                if steps == 0:
                    return dict(state="running", jobs=self.q.status())
                key, row, job = eligible[0]
                if job["state"] != "running":
                    task = row["contract"]["complexity_kind"]
                    quotes = [route.max_microusd for host in self._hosts(task) for route in self.workers[host]
                              if route.model in self.policy.primary_models and route.eligible(task, self.policy.destinations)]
                    if quotes and min(quotes) + self.policy.verification_microusd > self.budget.receipt()["available_microusd"]:
                        reasons["budget"] = "insufficient funds for build and mandatory verification"
                        break
                try:
                    self._step(key, row, job)
                except (KeyError, ValueError, PermissionError, subprocess.SubprocessError) as exc:
                    reasons[key] = str(exc) or "attempt requires reconciliation"
                    self.q.cancel(str(row["ticket_id"]))
                if steps is not None:
                    steps -= 1
            return self._finish(reasons)

    def freeze(self, charter, reason):
        self._bind(charter)
        if not self._read():
            raise ValueError("unknown charter")
        with self.budget._write() as db:
            if not db.execute("UPDATE unattended_runs SET state='frozen' WHERE id=? AND state IN ('running','candidate')",
                              (self.key,)).rowcount:
                raise ValueError("dispatch no longer active")
        self._fence(reason)
        self._finish({"stop": reason}, frozen=True)

    def apply(self, charter, receipt, *, approve):
        """Separate local application. Never retry an interrupted external write blindly."""
        with self._exclusive(charter):
            if not self._read() or self.spec["mode"] != "apply" or self.state != "candidate":
                raise PermissionError("no application authority")
            if not receipt or self.report["receipt"] != receipt:
                raise ValueError("wrong receipt")
            self._guard()
            reproduce(self.root, receipt, self.reviewers)
            proof = json.loads(read_artifact(receipt))
            candidate = proof["candidate"]
            if candidate["approval"] != self.key or approve(receipt, candidate["tree"], self.spec["approver"]) is not True:
                raise PermissionError("separate approval required")
            self._guard()
            if self.budget.receipt() != self.report["costs"]:
                raise ValueError("settlements changed")
            with self.q._transaction() as (jobs, _, db):
                if db.execute("SELECT 1 FROM relay_paused_v1 WHERE repo=?", (self.q.repo,)).fetchone():
                    raise PermissionError("paused")
                for row in proof["outcomes"].values():
                    if not row["receipt"]:
                        continue
                    job = jobs[str(row["ticket_id"])]
                    if any(other["state"] in ACTIVE and conflicts(job["claims"], other["claims"])
                           for other in jobs.values()):
                        raise ValueError("resource claimed by another job")
                    if (job.get("charter") != self.key or job.get("receipt") != row["receipt"]
                            or job["state"] != "candidate" or not db.execute(
                                "SELECT 1 FROM relay_proofs WHERE id=? AND state='verified'", (row["receipt"],)).fetchone()):
                        raise ValueError("ownership or proof changed")
                if not db.execute("UPDATE unattended_runs SET state='applying' WHERE id=? AND state='candidate'",
                                  (self.key,)).rowcount:
                    raise ValueError("already consumed")
                self._event(db, "applying", receipt=receipt)
            apply_verified_patch(self.root, candidate["base"], candidate["tree"], read_artifact(proof["patch"]))
            with self.q._transaction() as (jobs, _, db):
                for job in jobs.values():
                    if job.get("charter") == self.key and job["state"] == "candidate":
                        job["state"] = "verified"
                self.report.update(state="applied", applied=True)
                db.execute("UPDATE unattended_runs SET state='applied',report=? WHERE id=?",
                           (json.dumps(self.report), self.key))
                self._event(db, "applied", receipt=receipt)
            return self.report

    def deploy(self, charter, receipt, target, *, expected_content, approve):
        """Optional trusted deployment adapter. The target owns atomic content
        preconditions, protected backups and recovery. Never run project-supplied scripts.
        """
        with self._exclusive(charter):
            if (not self._read() or self.state != "applied" or self.report["receipt"] != receipt
                    or self.authorize(self.key, self.spec["approver"]) is not True):
                raise PermissionError("deployment requires an authorised applied candidate")
            proof = json.loads(read_artifact(receipt))
            tree = proof["candidate"]["tree"]
            def check():
                if (self.q.clock() >= self.spec["deadline"] or self._inputs() != self.spec["inputs"]
                        or self.authorize(self.key, self.spec["approver"]) is not True
                        or _git(self.root, "rev-parse", "HEAD").decode().strip() != self.spec["base"]
                        or _git(self.root, "write-tree").decode().strip() != tree
                        or _git(self.root, "diff", "--name-only") or not expected_content
                        or target.content_revision() != expected_content):
                    raise ValueError("release inputs or production content changed")

            check()
            if approve(receipt, tree, target.name, expected_content, self.spec["approver"]) is not True:
                raise PermissionError("separate deployment approval required")
            backup = target.protect(expected_content)
            if not backup or target.rehearse(backup) is not True:
                raise ValueError("recovery rehearsal required")
            check()
            with self.budget._write() as db:
                self._event(db, "deploying", target=target.name, receipt=receipt)
                db.execute("UPDATE unattended_runs SET state='deploying' WHERE id=?", (self.key,))
            try:
                target.publish(tree, expected_content)
                if target.content_revision() != expected_content or target.verify(receipt, tree) is not True:
                    raise ValueError("live divergence")
                state = "deployed"
            except Exception:
                # Never overwrite a concurrent production edit. Leave the release
                # fenced for manual recovery if compare-and-restore cannot proceed.
                state = "recovery_required"
                if (target.content_revision() == expected_content and target.restore(backup, expected_content) is True
                        and target.verify_restored(backup) is True):
                    state = "restored"
            self.report.update(state=state, deployed=state == "deployed", target=target.name)
            with self.budget._write() as db:
                self._event(db, state, target=target.name, receipt=receipt)
                db.execute("UPDATE unattended_runs SET state=?,report=? WHERE id=?",
                           (state, json.dumps(self.report), self.key))
            return self.report
