"""Opt-in comparisons under one coordinator claim, one approval and one verification hold.

Planners and builders are trusted, bounded Relay adapters. They get data, never a
worktree or publication callback. The winner still goes through Phase 4 handoff.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict

from distr.core.evals.engineering_baseline import compare
from distr.core.trust.independent import digest, evaluate, locked_suite, run_case
from distr.core.trust.relay_budget import amount
from .adaptive_relay import AdaptiveRun, _changes, _checkout, _edit, _files, _git
from .swarm_runtime import FileLeaseTable

STRATEGIES = ("minimal", "extension", "long_term")
TRIGGERS = {"substantial_uncertainty", "expensive_migration", "repeated_failure"}


def qualify(category, baseline, alternatives):
    """Phase 0 paired observations. Missing data or a quality regression veto promotion."""
    scores = compare(baseline, alternatives)
    controls = {e["outcome"] for e in baseline}
    eligible = len(controls) >= 10
    for events in (baseline, alternatives):
        costs = {}
        for e in events:
            eligible &= (e.get("category") == category and e.get("split") == "development"
                         and e.get("basis") == "observed" and e.get("cost_microusd") is not None
                         and e.get("elapsed_ms") is not None)
            key = e["outcome"]
            costs[key] = costs.get(key, 0) + (e.get("cost_microusd") or 0)
        eligible &= all(costs[e["outcome"]] <= amount(e["budget_microusd"]) for e in events)
    before, after = scores["baseline"], scores["candidate"]
    quality = (before["verified_outcomes"] == after["verified_outcomes"] == len(controls)
               and before["escaped_defects_14d"] is not None and after["escaped_defects_14d"] is not None
               and after["escaped_defects_14d"] <= before["escaped_defects_14d"])
    better = any(before[k] is not None and after[k] is not None and after[k] < before[k]
                 for k in ("cost_microusd", "attempt_elapsed_ms"))
    return dict(category=category, matched=len(controls), automatic=bool(eligible and quality and better),
                **scores)


def rank(rows, weights):
    """Anonymous, order-independent ranking. Smaller measurements are preferable."""
    if len(weights) != 3 or not all(amount(n) > 0 for n in weights):
        raise ValueError("three positive frozen weights required")
    valid = []
    for row in rows:
        if row["passed"]:
            row["score"] = sum(w * amount(row[k]) for w, k in zip(
                weights, ("performance", "maintenance", "cost_microusd")))
            valid.append(row)
    valid.sort(key=lambda r: (r["score"], r["digest"]))
    if not valid or (len(valid) > 1 and valid[0]["score"] == valid[1]["score"]):
        return None
    return valid[0]["digest"]


def expire_artifacts(budget, now):
    """Delete only expired private, losing patches. Decisions and call receipts survive."""
    with budget._write() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS relay_experiments (
                    account TEXT, attempt TEXT, decision TEXT, PRIMARY KEY(account,attempt))""")
        db.execute("""CREATE TABLE IF NOT EXISTS relay_unused (
                    account TEXT, attempt TEXT, digest TEXT, expires REAL, patch BLOB,
                    PRIMARY KEY(account,attempt,digest))""")
        return db.execute("DELETE FROM relay_unused WHERE account=? AND expires<=?",
                          (budget.account, now)).rowcount


class Variant(AdaptiveRun):
    def __init__(self, parent, kind, routes, proposal):
        super().__init__(parent.chat_id, parent.scheduler, parent.token, parent.plan, parent.policy,
                         parent.routes, parent.cancelled, parent.trust)
        self.selected = routes
        self.proposal = proposal
        self.base = parent.base
        self.writes = list(parent.writes)
        self.checks = list(parent.checks)
        self.budget = parent.budget
        self.call_prefix = f"option:{kind}:"
        self.charge_tags = dict(option=kind, experiment_cap=self.policy.comparison.cap_microusd)
        self.leases = FileLeaseTable()
        self.patch = None

    def guard(self, *, inputs=False):
        # Coordinator rechecks the graph and input hash around the whole wave.
        # No graph SQLite connection crosses a worker thread.
        super().guard(inputs=False)

    def invoke(self, route, call_id, reason, payload):
        if reason in ("repair", "approved escalation"):
            raise ValueError("comparison attempt failed")
        return super().invoke(route, call_id, reason, dict(payload, approach=self.proposal))

    def retain(self, manifest, patch):
        self.patch = patch

    def build_once(self):
        try:
            with tempfile.TemporaryDirectory(prefix="relay-option-") as scratch:
                self.blackboard_path = os.path.join(scratch, "messages.db")
                return self.stage(), self.patch
        except Exception as exc:
            return None, f"build failed ({type(exc).__name__})"


class ComparisonRun(AdaptiveRun):
    def __init__(self, *args, reviewers=None, choose=None, evidence=None, capacity=1, enabled=True):
        super().__init__(*args)
        self.config = deepcopy(self.policy.comparison)
        self.reviewers = reviewers or {}
        self.choose = choose
        self.evidence = deepcopy(evidence)
        self.capacity = capacity
        self.enabled = enabled
        self.pending = {}
        self.record = dict(policy=json.loads(json.dumps(asdict(self.config))), attempt=self.attempt, approval=self.approval,
                           ticket=self.token["ticket_id"], options=[], selected=None)

    def retain(self, manifest, patch):
        # Only the coordinator can move a patch into the Phase 4 inbox. Defer
        # that write until the decision and the patch can commit together.
        self.pending[manifest["digest"]] = manifest, patch

    def run(self):
        result = super().run()
        if self.held:
            with self.scheduler._transaction() as (jobs, _, db):
                job = jobs.get(self.token["ticket_id"])
                if result["ok"] and (self.cancelled.is_set() or not job or job["state"] != "running"
                                     or job["attempt"] != self.attempt or job["generation"] != self.token["generation"]):
                    result.pop("candidate")
                    result.update(ok=False, status="blocked", reason="cancelled or expired before selection")
                    db.execute("""UPDATE relay_calls SET settled=0,outcome=? WHERE account=? AND call_id=?
                                  AND settled IS NULL""",
                               (json.dumps(dict(status="released")), self.policy.account, self.verification_id))
                self._record(db, result)
            result["receipt"] = self.budget.receipt(self.attempt)
        result["comparison"] = self.record
        return result

    def _record(self, db, result):
        if result["ok"]:
            manifest, patch = self.pending[self.record["selected"]]
            db.execute("INSERT INTO relay_candidates VALUES (?,?,?,?)",
                       (self.policy.account, self.attempt, json.dumps(manifest, sort_keys=True), patch))
        self.record["status"] = result["status"]
        if not result["ok"]:
            self.record["reason"] = result["reason"]
            self.record["selected"] = None
        if "receipt" in result:
            calls = result["receipt"]["calls"]
            self.record["spent_microusd"] = sum(c["cost_microusd"] or 0 for c in calls)
            self.record["unsettled"] = [c["call_id"] for c in calls if c["outcome"] is None
                                         and c["call_id"] != self.verification_id]
        for row in self.record["options"]:
            if not row.get("reason") and row.get("digest") != self.record["selected"]:
                row["reason"] = self.record.get("reason", "not selected")
        db.execute("INSERT INTO relay_experiments VALUES (?,?,?)",
                   (self.policy.account, self.attempt, json.dumps(self.record, sort_keys=True)))
        for key, (_, patch) in self.pending.items():
            if key != self.record["selected"]:
                db.execute("INSERT OR IGNORE INTO relay_unused VALUES (?,?,?,?,?)",
                           (self.policy.account, self.attempt, key,
                            self.scheduler.clock() + self.config.retention_seconds, patch))

    def baseline(self, reason):
        self.record.update(reason=reason, mode="single")
        manifest = super().stage()
        self.record["selected"] = manifest["digest"]
        return manifest

    def costs(self, kind):
        calls = self.budget.receipt(self.attempt)["calls"]
        return sum(c["cost_microusd"] if c["cost_microusd"] is not None else c["max_microusd"]
                   for c in calls if c["quote"].get("option") == kind)

    def routes_for(self, model):
        if model not in self.policy.primary_models:
            raise ValueError("unapproved builder")
        return {s.worker_id: self.select(s.operation or s.complexity_kind, (model,)) for s in self.plan.shards}

    def propose(self, row, planner, inputs, suite):
        kind = row["kind"]
        self.charge_tags = dict(option=kind, experiment_cap=self.config.cap_microusd)
        answer = self.invoke(planner, "plan:" + kind, "planning", dict(inputs, strategy=kind))
        if answer.get("ok") is not True:
            raise ValueError("planner failed")
        proposal = answer.get("proposal", {})
        if not isinstance(proposal, dict):
            raise ValueError("invalid proposal")
        fields = ("approach", "impact", "reuse", "migration_risk", "reversibility", "test_strategy")
        if not all(isinstance(proposal.get(k), str) and proposal[k].strip() for k in fields):
            raise ValueError("incomplete proposal")
        if (not isinstance(proposal.get("paths"), list) or not proposal["paths"]
                or not set(proposal["paths"]) <= set(self.writes)
                or proposal.get("restrictions") != inputs["restrictions"]
                or proposal.get("checks") != self.checks or proposal.get("contract") != self.plan.frozen_contracts):
            raise ValueError("scope or mandatory constraint violation")
        row["proposal"] = {k: proposal[k] for k in (*fields, "paths")}
        row["proposal"]["implementation_microusd"] = amount(proposal.get("implementation_microusd"))
        if suite.get("experiment_case"):
            edits = proposal.get("experiment")
            if not edits or len(json.dumps(edits).encode()) > 8192:
                raise ValueError("missing or oversized experiment")
            with _checkout(self.root, self.base) as scratch:
                _edit(scratch, edits, proposal["paths"])
                _changes(scratch, self.base, proposal["paths"])
                probe = run_case(suite["experiment_case"], scratch)
                row["experiment"] = dict(status=probe["status"], evidence=digest(probe))
                if probe["status"] != "passed":
                    raise ValueError("experiment failed")
        return row["proposal"]

    def assess(self, row, manifest, patch, suite):
        key = manifest["digest"]
        self.pending[key] = (manifest, patch)
        row.update(digest=key, tree=manifest["tree"], cost_microusd=self.costs(row["kind"]))
        if not set(manifest["touched_files"]) <= set(row["proposal"]["paths"]):
            row["reason"] = "implementation exceeded proposal"
            return
        with _checkout(self.root, self.base) as stage:
            _git(stage, "apply", "--index", "-", data=patch)
            if _git(stage, "write-tree").decode().strip() != manifest["tree"]:
                raise ValueError("candidate changed")
            row["maintenance"] = sum(line.startswith((b"+", b"-")) and not line.startswith((b"+++", b"---"))
                                     for line in patch.splitlines())
            # Measure the same frozen workload for all candidates, excluding reviewer latency.
            workload = suite.get("performance_case") or next(
                (c for c in suite["cases"] if c["assertion"] == "behaviour"), None)
            if not workload:
                raise ValueError("missing behavioural workload")
            start = time.perf_counter_ns()
            timed = run_case(workload, stage)
            row["performance"] = (time.perf_counter_ns() - start) // 1_000_000
            checks = [timed, *evaluate(stage, manifest, patch, suite, self.reviewers)]
        row["checks"] = [dict(assertion=c["assertion"], status=c["status"], evidence=digest(c)) for c in checks]
        row["passed"] = all(c["status"] == "passed" or
                            (c["status"] == "not_applicable" and c.get("decision")) for c in checks)
        if not row["passed"]:
            row["reason"] = "failed required check"

    def stage(self):
        expire_artifacts(self.budget, self.scheduler.clock())
        cfg = self.config
        if cfg.baseline:
            self.selected = self.routes_for(cfg.baseline)
        if not self.enabled or cfg.trigger not in TRIGGERS:
            return self.baseline("disabled or routine work")
        if not cfg.question.strip() or not cfg.category.strip() or not cfg.baseline:
            raise ValueError("missing question, category or baseline")
        rank([], cfg.weights)
        amount(cfg.retention_seconds)
        if (type(cfg.parallelism) is not int or type(self.capacity) is not int
                or not 1 <= cfg.parallelism <= 3 or self.capacity < 1):
            raise ValueError("no comparison capacity")
        if not self.policy.verification_suite:
            raise ValueError("independent verification must be locked before comparing")
        suite = locked_suite(self.budget, self.policy.verification_suite, self.plan)
        budget = min(amount(cfg.cap_microusd), self.budget.receipt()["available_microusd"])
        benefit = amount(cfg.expected_value_microusd)
        options = {kind: (planner, builder) for kind, planner, builder in cfg.options}
        if len(options) != len(cfg.options) or not set(options) <= set(STRATEGIES):
            raise ValueError("unknown or duplicate strategy")
        self.record.update(mode="comparison", base=self.base, suite=self.policy.verification_suite,
                           input_revision=self.token["version"])
        admitted = []
        extra = 0
        refinement = (2 * self.select("refinement", self.policy.refinement_models).max_microusd
                      if self.policy.refinement_models else 0)
        baseline_bound = sum(r.max_microusd for r in self.selected.values()) + refinement
        for kind in STRATEGIES:
            if kind not in options:
                continue
            model, builder = options[kind]
            row = dict(kind=kind, passed=False)
            self.record["options"].append(row)
            try:
                planner = self.select("planning", (model,))
                routes = self.routes_for(builder)
            except ValueError:
                row["reason"] = "ineligible route"
                continue
            maximum = planner.max_microusd + sum(r.max_microusd for r in routes.values()) + refinement
            incremental = maximum if admitted else max(planner.max_microusd, maximum - baseline_bound)
            if maximum > budget:
                row["reason"] = "protect verification reserve or experiment cap"
                continue
            if extra + incremental >= benefit:
                row["reason"] = "expected benefit does not exceed extra cost"
                continue
            budget -= maximum
            extra += incremental
            admitted.append((row, planner, routes))
        if len(admitted) < 2:
            return self.baseline("insufficient distinct affordable options")

        with _checkout(self.root, self.base) as base:
            inputs = dict(question=cfg.question, files=_files(base, self.writes),
                          experiment_required=bool(suite.get("experiment_case")),
                          restrictions=self.spec.get("restrictions", []), base=self.base)
        seen, variants = set(), []
        estimated_extra = sum(planner.max_microusd for _, planner, _ in admitted)
        for row, planner, routes in admitted:
            self.guard(inputs=True)
            try:
                proposal = self.propose(row, planner, inputs, suite)
                label = " ".join(proposal["approach"].casefold().split())
                if label in seen:
                    raise ValueError("duplicate approach")
                if variants:
                    if estimated_extra + proposal["implementation_microusd"] >= benefit:
                        raise ValueError("implementation estimate exhausts expected benefit")
                    estimated_extra += proposal["implementation_microusd"]
                seen.add(label)
                variants.append((row, Variant(self, row["kind"], routes, proposal)))
            except (ValueError, TypeError, KeyError, OSError) as exc:
                row["reason"] = str(exc)
            row["cost_microusd"] = self.costs(row["kind"])
        self.charge_tags = {}
        self.guard(inputs=True)
        slots = max(1, (os.cpu_count() or 1) - 1)
        with ThreadPoolExecutor(max_workers=min(cfg.parallelism, self.capacity, slots)) as pool:
            futures = [(row, pool.submit(variant.build_once)) for row, variant in variants]
            for row, future in futures:
                manifest, patch = future.result()
                row["cost_microusd"] = self.costs(row["kind"])
                self.guard(inputs=True)
                if manifest is None:
                    row["reason"] = patch
                else:
                    self.assess(row, manifest, patch, suite)

        rows = self.record["options"]
        best = rank(rows, cfg.weights)
        self.record["recommended"] = best
        eligible = {r["digest"] for r in rows if r["passed"]}
        if not eligible:
            raise ValueError("no independently passing candidate")
        if any(c["outcome"] is None and c["max_microusd"] and c["call_id"] != self.verification_id
               for c in self.budget.receipt(self.attempt)["calls"]):
            raise ValueError("reconcile unknown charges before selection")
        automatic = False
        if self.evidence and cfg.evidence_digest and digest(self.evidence) == cfg.evidence_digest:
            evaluation = qualify(cfg.category, self.evidence["baseline"], self.evidence["alternatives"])
            automatic = evaluation["automatic"]
            self.record["evaluation"] = evaluation
        self.record["automatic"] = automatic
        if automatic and best:
            selected = best
        elif self.choose:
            anonymous = [{k: r[k] for k in ("digest", "performance", "maintenance", "cost_microusd", "score", "checks")}
                         for r in rows if r["passed"]]
            for item in anonymous:
                item["diff"] = self.pending[item["digest"]][1].decode(errors="replace")
            try:
                selected = self.choose(deepcopy(sorted(anonymous, key=lambda r: r["digest"])))
            except Exception as exc:
                raise ValueError("selection unavailable") from exc
        else:
            selected = None
        if selected not in eligible:
            raise ValueError("unresolved trade-off requires manual selection")
        for row in rows:
            if row["passed"] and row["digest"] != selected:
                row["reason"] = "higher weighted loss" if selected == best else "manual trade-off"
        self.guard(inputs=True)
        if self.base != _git(self.root, "rev-parse", "HEAD").decode().strip():
            raise ValueError("changed base")
        manifest, patch = self.pending[selected]
        self.retain(manifest, patch)
        self.record["selected"] = selected
        return manifest
