"""Bounded execution of an approved Relay plan. No worker gets a live checkout.

Adapters are trusted coordinator code, pinned to an approved destination. They
receive JSON data only and return edits (relative path -> text, null deletes).
Model output is never executed. Verification is a separate handoff.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from distr.core.trust.relay_budget import RelayBudget, amount
from .durable_scheduler import canonical_path, claims, conflicts
from .execution_router import select_relay_route
from .relay_engine import decide_polish_policy, relay_approval
from .swarm_merge import merge_and_verify_worktrees
from .swarm_runtime import SwarmBlackboard, run_swarm_wave


def _git(root, *args, data=None):
    return subprocess.run(["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", *args],
                          input=data, capture_output=True, check=True, timeout=60).stdout


@contextmanager
def _checkout(root, base):
    with tempfile.TemporaryDirectory(prefix="decisions-relay-") as folder:
        path = Path(folder).resolve() / "worker"
        _git(root, "worktree", "add", "--detach", str(path), base)
        try:
            yield path
        finally:
            _git(root, "worktree", "remove", "--force", str(path))


def _files(worktree, paths):
    result = {}
    for name in paths:
        path = worktree / name
        if canonical_path(name, worktree) != name or path.is_symlink() or path.is_dir():
            raise ValueError("builders require concrete, non-aliased files")
        result[name] = path.read_bytes().decode() if path.exists() else None
    return result


def _edit(worktree, edits, owned):
    if not isinstance(edits, dict) or not set(edits) <= set(owned):
        raise ValueError("write outside approved shard")
    for name, value in edits.items():
        path = worktree / name
        if canonical_path(name, worktree) != name or path.is_symlink():
            raise ValueError("unsafe candidate path")
        if value is None:
            path.unlink()
        elif isinstance(value, str):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value.encode())
        else:
            raise ValueError("expected text edit")
        _git(worktree, "--literal-pathspecs", "add", "-f", "--", name)


def _changes(worktree, base, allowed):
    # Include unstaged and ignored paths in the audit, even though only the
    # approved index is ever exported.
    if (_git(worktree, "diff", "--no-ext-diff", "--name-only", "-z")
            or _git(worktree, "ls-files", "--others", "-z")):
        raise ValueError("unexpected worktree write outside staged edits")
    raw = _git(worktree, "diff", "--cached", "--no-renames", "--name-only", "-z", base)
    names = sorted(p.decode() for p in raw.split(b"\0") if p)
    if not names or not set(names) <= set(allowed):
        raise ValueError("empty candidate or write outside approved scope")
    return names


class AdaptiveRun:
    def __init__(self, chat_id, scheduler, token, plan, policy, routes, cancelled, trust_profile):
        self.chat_id, self.scheduler = chat_id, scheduler
        self.token, self.plan = deepcopy(token), deepcopy(plan)
        self.spec = self.token["spec"]
        self.attempt = self.token["attempt"]
        self.root = scheduler.root
        self.policy, self.routes = policy, tuple(routes)
        self.cancelled = cancelled or threading.Event()
        self.trust = trust_profile
        self.budget = None
        self.verification_id = self.attempt + ":verification"
        self.held = False
        self.approval = relay_approval(self.plan, policy)
        self.checks = list(self.plan.acceptance_checks)
        self.writes = []
        self.selected = {}
        self.call_prefix = ""
        self.charge_tags = {}
        self.learned = {"version": "incumbent-v1"}
        self.leases = None
        self.blackboard_path = scheduler.db_path

    def guard(self, *, inputs=False):
        if self.cancelled.is_set():
            raise ValueError("cancelled")
        if not self.scheduler.validate_attempt(self.token, check_inputs=inputs):
            raise ValueError("expired claim or changed inputs")

    def select(self, task, allowed, *, primary=False):
        routes = self.routes
        if primary:
            routes = [self.calibrate(r) for r in routes
                      if r.model in allowed and r.eligible(task, self.policy.destinations)]
        return select_relay_route(routes, task, self.policy.destinations, allowed_models=allowed)

    def calibrate(self, route):
        """Blend the quoted prior with settled builder chains at the same rate."""
        costs = [route.expected_microusd, route.repair_microusd, route.escalation_microusd]
        samples = failures = 0
        for key, call in self.history.items():
            quote = call["quote"]
            if (quote.get("reason") != "primary" or not key.endswith(":0")
                    or quote.get("selected") != route.model or quote.get("task") != route.task
                    or quote.get("destination") != route.destination
                    or quote.get("rate_version") != route.rate_version
                    or call["max_microusd"] != route.max_microusd):
                continue
            chain = [self.history[key[:-1] + i] for i in "012" if key[:-1] + i in self.history]
            if any(not c["outcome"] or c["outcome"].get("status") not in {"ok", "failed"} for c in chain):
                continue
            samples += 1
            failures += call["outcome"]["status"] == "failed"
            for index, item in enumerate(chain):
                costs[index] += item["cost_microusd"]
        execution, repair, escalation = [n // (samples + 1) for n in costs]
        return replace(route, expected_microusd=execution, repair_microusd=repair,
                       escalation_microusd=escalation, observations=samples, failures=failures)

    def preflight(self):
        self.guard(inputs=True)
        spec, plan = self.spec, self.plan
        if (spec.get("relay_approval") != self.approval or str(plan.ticket_id) != self.token["ticket_id"]
                or str(plan.project_key) != str(spec.get("project_id")) or spec.get("read_only")):
            raise ValueError("plan does not match approval")
        if not plan.original_request.strip() or not plan.shards or not plan.frozen_contracts.strip():
            raise ValueError("incomplete contract")
        if spec.get("interface_contract") != plan.frozen_contracts:
            raise ValueError("interface contract changed")
        required = set(spec.get("acceptance_checks", [])) | set((self.token.get("impact") or {}).get("checks", []))
        if not required or not required.issubset(self.checks) or not all(c.strip() for c in self.checks):
            raise ValueError("missing acceptance checks")
        scope = [canonical_path(p, self.root) for p in spec.get("file_scope", [])]
        budget = RelayBudget(self.scheduler.db_path, self.policy.account, self.policy.cap_microusd)
        if self.policy.verification_suite:
            from distr.core.trust.independent import locked_suite
            suite = locked_suite(budget, self.policy.verification_suite, plan)
            regression = self.learned.get("regression")
            if regression:
                if (regression not in {case["assertion"] for case in suite["cases"]}
                        or regression in suite.get("exclusions", {})):
                    raise ValueError("approved suite missing pilot regression")
                self.checks.append(regression)
        primary_models = self.policy.primary_models
        if "route" in self.learned:
            if self.learned["route"] not in primary_models:
                raise ValueError("unapproved pilot route")
            primary_models = (self.learned["route"],)
        self.history = {c["call_id"]: c for c in budget.receipt()["calls"]
                        if c["quote"].get("attempt") != self.attempt}
        seen = {}
        for shard in plan.shards:
            if not shard.worker_id.strip() or shard.worker_id in self.selected or not shard.task.strip():
                raise ValueError("missing task or duplicate worker")
            paths = [canonical_path(p, self.root) for p in shard.owned_paths]
            if not paths or paths != list(shard.owned_paths) or len(set(paths)) != len(paths):
                raise ValueError("invalid shard paths")
            for name in paths:
                if not any(name == p or name.startswith(p + "/") for p in scope):
                    raise ValueError("write outside approved ticket")
                current = claims({"file_scope": [name]}, self.root)
                if conflicts(seen, current):
                    raise ValueError("overlapping writes")
                seen.update(current)
            self.writes.extend(paths)
            self.checks.extend(shard.acceptance_checks)
            self.selected[shard.worker_id] = self.select(shard.operation or shard.complexity_kind,
                                                        primary_models, primary=True)
        if self.policy.refinement_models:
            self.select("refinement", self.policy.refinement_models)
        self.checks = sorted(set(self.checks))
        self.base = _git(self.root, "rev-parse", "HEAD").decode().strip()
        # Never build against an older version of the user's uncommitted inputs.
        if _git(self.root, "--literal-pathspecs", "status", "--porcelain", "--ignored",
                "--untracked-files=all", "--", *self.writes):
            raise ValueError("claimed inputs have uncommitted changes")
        self.budget = budget
        self.budget.reserve(self.verification_id, self.policy.verification_microusd,
                            attempt=self.attempt, reason="mandatory verification")
        self.held = True

    def invoke(self, route, call_id, reason, payload):
        self.guard()
        request = dict(payload, contract=self.plan.frozen_contracts, checks=self.checks,
                       restrictions=self.spec.get("restrictions", []), request=self.plan.original_request,
                       impact_revision=(self.token.get("impact") or {}).get("revision"))
        if self.learned.get("context") == "omit_retry_detail":
            request.pop("previous_failure", None)
        raw = json.dumps(request, sort_keys=True, allow_nan=False)
        if len(raw.encode()) > route.max_input_bytes:
            raise ValueError("input exceeds approved bound")
        key = self.attempt + ":" + self.call_prefix + call_id
        self.budget.reserve(key, route.max_microusd, attempt=self.attempt, selected=route.model,
                            reason=reason, destination=route.destination, task=route.task,
                            rate_version=route.rate_version, max_output_tokens=route.max_output_tokens,
                            observations=route.observations, failures=route.failures,
                            estimate_microusd=route.estimate, policy_version=self.learned["version"], **self.charge_tags)
        # If transport fails after sending, retain the full reservation for reconciliation.
        try:
            self.guard()
        except ValueError:
            self.budget.settle(key, 0, status="not_sent")
            raise
        try:
            result = route.invoke(json.loads(raw), model=route.model, destination=route.destination,
                                  max_output_tokens=route.max_output_tokens,
                                  max_microusd=route.max_microusd, call_id=key)
        except Exception as exc:
            raise ValueError(f"unconfirmed provider settlement for {key}") from exc
        actual = result["actual_model"]
        destination = result["destination"]
        used = amount(result["output_tokens"])
        valid = (actual == route.model and destination == route.destination and used <= route.max_output_tokens)
        self.budget.settle(key, result["cost_microusd"], actual=actual, destination=destination,
                           output_tokens=used, status="rejected" if not valid else
                           "ok" if result.get("ok") is True else "failed",
                           reason=str(result.get("error", ""))[:300])
        if not valid:
            raise ValueError("unapproved route or output limit exceeded")
        self.guard()
        return result

    def build(self, shard):
        worker = shard["worker_id"]
        primary = self.selected[worker]
        route = primary
        paths = shard["owned_paths"]
        failure = ""
        for index, reason in enumerate(("primary", "repair", "approved escalation")):
            if index == 2:
                alternatives = set(self.policy.escalation_models) - {primary.model}
                if not alternatives:
                    break
                route = self.select(shard["operation"], alternatives)
            root = self.worktrees[worker]
            result = self.invoke(route, f"builder:{worker}:{index}", reason, {
                "shard": shard, "files": _files(root, paths), "previous_failure": failure,
            })
            if not isinstance(result.get("edits", {}), dict) or not set(result.get("edits", {})) <= set(paths):
                raise ValueError("write outside approved shard")
            if result.get("ok") is True:
                _edit(root, result["edits"], paths)
                return {"ok": True, "paths": _changes(root, self.base, paths)}
            failure = str(result.get("error", "builder failed"))[:300]
            if result.get("retryable") is False:
                break
        return {"ok": False, "error": failure or "builder failed"}

    def review_policy(self, paths):
        return decide_polish_policy(paths, trust_profile=self.trust,
                                    is_sensitive=self.plan.is_sensitive or self.spec.get("is_sensitive", False))

    def stage(self):
        from contextlib import ExitStack

        with ExitStack() as stack:
            board = stack.enter_context(SwarmBlackboard(self.blackboard_path))
            board.post(self.chat_id, "architect", "contract", self.plan.frozen_contracts,
                       metadata={"approval": self.approval, "attempt": self.attempt,
                                 "interfaces": {s.worker_id: s.interface_contract for s in self.plan.shards}})
            self.worktrees = {s.worker_id: stack.enter_context(_checkout(self.root, self.base))
                              for s in self.plan.shards}
            wave = run_swarm_wave(self.chat_id, [s.to_wave_dict() for s in self.plan.shards],
                                  runner=self.build, blackboard=board, lease_table=self.leases)
            self.guard(inputs=True)
            if not wave["all_passed"]:
                failures = [r.get("error", "failed") for r in wave["results"] if not r["ok"]]
                raise ValueError("; ".join(failures) or "lease conflict")
            for shard in self.plan.shards:
                _changes(self.worktrees[shard.worker_id], self.base, shard.owned_paths)
            combined = merge_and_verify_worktrees(
                self.root, list(self.worktrees.values()), original_request=self.plan.original_request,
                apply_to_repo=False, stage_base=self.base, blackboard=board, chat_id=self.chat_id,
            )
            if not combined["ok"] or not combined.get("patch"):
                raise ValueError(combined["status"])
            stage = stack.enter_context(_checkout(self.root, self.base))
            _git(stage, "apply", "--index", "-", data=combined["patch"])
            paths = _changes(stage, self.base, self.writes)
            if set(paths) != {p for result in wave["results"] for p in result["paths"]}:
                raise ValueError("combined patch lost shard edits")
            policy = self.review_policy(paths)
            passes = 0
            if self.policy.refinement_models and policy["should_polish"]:
                route = self.select("refinement", self.policy.refinement_models)
                for index in range(policy["max_passes"]):
                    result = self.invoke(route, f"refinement:{index}", "optional refinement",
                                         {"files": _files(stage, paths), "policy": policy})
                    if result.get("ok") is not True:
                        raise ValueError("refinement failed")
                    passes += 1
                    findings = amount(result["material_findings"])
                    if not findings:
                        if result.get("edits"):
                            raise ValueError("unexpected edits without findings")
                        break
                    _edit(stage, result["edits"], paths)
                    paths = _changes(stage, self.base, self.writes)
            patch = _git(stage, "diff", "--cached", "--binary", "--no-ext-diff",
                         "--no-textconv", "--no-renames", self.base)
            tree = _git(stage, "write-tree").decode().strip()
            manifest = dict(base=self.base, tree=tree, patch_sha256=hashlib.sha256(patch).hexdigest(),
                            suite=self.policy.verification_suite,
                            approval=self.approval, ticket_id=self.token["ticket_id"],
                            project=self.plan.project_key, attempt=self.attempt, chat_id=self.chat_id,
                            generation=self.token["generation"], input_version=self.token["version"],
                            impact_revision=(self.token.get("impact") or {}).get("revision"),
                            request=self.plan.original_request, interface_contract=self.plan.frozen_contracts,
                            restrictions=self.spec.get("restrictions", []), acceptance_checks=self.checks,
                            verification_reservation=self.verification_id, required_reviews=policy["reviews"],
                            touched_files=paths, refinement_passes=passes, verification="pending")
            manifest["policy_version"] = self.learned["version"]
            if self.policy.learning:
                manifest["actual_models"] = [
                    c["outcome"]["actual"] for c in self.budget.receipt(self.attempt)["calls"]
                    if (c["outcome"] or {}).get("actual")
                    and c["quote"].get("option") == self.charge_tags.get("option")
                ]
            manifest["digest"] = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
            self.guard(inputs=True)
            if self.base != _git(self.root, "rev-parse", "HEAD").decode().strip():
                raise ValueError("stale Git base")
            self.retain(manifest, patch)
        return manifest

    def retain(self, manifest, patch):
        self.budget.save_candidate(self.attempt, manifest, patch)

    def run(self):
        report = {"ok": False, "verified": False, "landed": False, "attempt": self.attempt}
        if self.plan.needs_clarification or self.spec.get("needs_clarification"):
            return dict(report, status="needs_clarification", question=self.plan.clarification_question)
        try:
            self.preflight()
            result = self.stage()
            report.update(ok=True, status="staged", candidate=result)
        except (ValueError, KeyError, OSError, TypeError, subprocess.SubprocessError) as exc:
            if self.held:
                self.budget.settle(self.verification_id, 0, status="released")
                self.scheduler.release(self.token)
            report.update(status="cancelled" if self.cancelled.is_set() else "blocked", reason=str(exc))
        if self.budget is not None:
            report["receipt"] = self.budget.receipt(self.attempt)
        return report
