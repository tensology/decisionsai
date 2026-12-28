"""Opt-in coordinator gate. Local, trusted checks only, no paid review calls.

Lock private command/answer pairs before approving the Relay plan. Every check
runs in a fresh export with no Git metadata. This isolates files, not hostile
code. Use only project-approved commands and trusted local repositories.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import signal
import subprocess
import tempfile
import uuid
from dataclasses import asdict, replace
from pathlib import Path

from distr.core.state_store import cas
from distr.core.work_intake.acceptance_compiler import AcceptanceContract
from distr.core.workflow.adaptive_relay import _checkout, _git, _changes
from distr.core.workflow.relay_engine import decide_polish_policy
from .blind_verifier import independent_review, verify_patch_blindly
from .relay_budget import RelayBudget
from .shadow_replay import rehearse_reverse


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def budget_for(scheduler, policy):
    return RelayBudget(scheduler.db_path, policy.account, policy.cap_microusd)


def prepare_verification(scheduler, plan, policy, generate):
    """Run the independent case generator once. Only the suite digest goes into approval."""
    criteria = asdict(plan)
    suite = dict(plan=criteria, **generate(json.loads(json.dumps(criteria))))
    if not suite.get("version") or not suite.get("cases"):
        raise ValueError("versioned verification cases required")
    views = suite.get("views", [])
    if (not isinstance(views, (tuple, list)) or len(set(views)) != len(views)
            or any(not re.fullmatch(r".+ [1-9]\d*x[1-9]\d*", view) for view in views)):
        raise ValueError("views must identify a unique screen, state and WIDTHxHEIGHT")
    ids = set()
    for case in suite["cases"]:
        if not case["assertion"].strip() or case["assertion"] in ids or not case.get("version"):
            raise ValueError("checks need unique assertion names and versions")
        ids.add(case["assertion"])
        if type(case.get("timeout", 30)) not in (int, float) or not 0 < case.get("timeout", 30) <= 300:
            raise ValueError("invalid verification time bound")
    key = digest(suite)
    with budget_for(scheduler, policy)._write() as db:
        db.execute("CREATE TABLE IF NOT EXISTS relay_suites (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS relay_proofs (
            seq INTEGER PRIMARY KEY, repo TEXT, ticket TEXT, attempt TEXT,
            id TEXT UNIQUE, state TEXT, body TEXT)""")
        db.execute("INSERT OR IGNORE INTO relay_suites VALUES (?,?)", (key, json.dumps(suite)))
    return replace(policy, verification_suite=key)


def locked_suite(budget, key, plan=None):
    with budget._write() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='relay_suites'").fetchone():
            raise ValueError("no pre-dispatch suite")
        row = db.execute("SELECT body FROM relay_suites WHERE id=?", (key,)).fetchone()
    suite = json.loads(row[0]) if row else {}
    if not key or digest(suite) != key or (plan and digest(suite["plan"]) != digest(asdict(plan))):
        raise ValueError("private suite missing or plan changed")
    return suite


def run_case(case, stage):
    """Compare output to an answer held by the coordinator, outside the export."""
    cmd = case.get("command")
    row = dict(assertion=case["assertion"], version=case["version"], command=cmd,
               status="unavailable", exit=None, timeout=case.get("timeout", 30))
    if not isinstance(cmd, list) or not cmd or not all(isinstance(p, str) for p in cmd):
        return dict(row, finding="command unavailable")
    with tempfile.TemporaryDirectory(prefix="relay-case-") as directory:
        root = Path(directory) / "source"
        root.mkdir()
        _git(stage, "checkout-index", "--all", "--prefix=" + str(root) + "/")
        env = dict(HOME=directory, TMPDIR=directory, PATH=os.defpath, LC_ALL="C",
                   PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
        try:
            proc = subprocess.Popen(cmd, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        except OSError as exc:
            return dict(row, finding=str(exc))
        try:
            out, err = proc.communicate(timeout=row["timeout"])
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, err = proc.communicate()
            row["finding"] = "timeout"
        row.update(exit=proc.returncode, stdout=out.decode(errors="replace"), stderr=err.decode(errors="replace"))
    if row.get("finding"):
        return row
    output = row["stdout"].strip()
    if proc.returncode == 5 or re.search(r"\b(?:skipped|not run|no tests ran)\b", output + "\n" + row["stderr"], re.I):
        return dict(row, status="skipped")
    if proc.returncode:
        return dict(row, status="failed")
    if not output or not isinstance(case.get("expected"), str) or not case["expected"].strip():
        return dict(row, finding="empty evidence or missing expected answer")
    return dict(row, status="passed" if output == case["expected"] else "failed")


def obligations(manifest, suite, patch):
    paths = manifest["touched_files"]
    reviews = set(manifest["required_reviews"]) | set(decide_polish_policy(paths)["reviews"])
    reviews.update(suite.get("review_categories", []))
    required = set(manifest["acceptance_checks"]) | {"behaviour", "regression"}
    required.update(suite.get("required", []))
    diff = patch.decode(errors="replace")
    if re.search(r"(?im)^[-+].*\b(?:permission|authorize|is_admin|password|access_token)\b", diff):
        reviews.add("security")
    if re.search(r"(?im)^[-+].*<(?:form|input|button|dialog)\b", diff):
        reviews.add("visual")
    if "visual" in reviews:
        required.update(("journeys", "accessibility"))
    if any(re.search(r"migration|schema|\.sql$", p, re.I) for p in paths) or re.search(
            r"(?im)^[-+].*\b(?:DROP TABLE|DELETE FROM|TRUNCATE TABLE|ALTER TABLE)\b", diff):
        required.update(("data integrity", "data restore"))
        reviews.add("security")
    if len(paths) > 1 or any(re.search(r"api|endpoint|consumer|contract", p, re.I) for p in paths):
        required.add("integration")
    if any(re.search(r"cache|query|performance|benchmark", p, re.I) for p in paths):
        required.add("performance")
    return required, reviews


def evaluate(stage, manifest, patch, suite, reviewers):
    required, reviews = obligations(manifest, suite, patch)
    exclusions = suite.get("exclusions", {})
    cases = {c["assertion"]: c for c in suite["cases"]}
    checks = []
    for name in sorted(required | set(cases) | set(exclusions)):
        if name not in required and isinstance(exclusions.get(name), str) and exclusions[name].strip():
            checks.append(dict(assertion=name, status="not_applicable", decision=exclusions[name]))
        elif name not in cases or name in exclusions:
            checks.append(dict(assertion=name, status="unavailable", finding="missing or improperly excluded check"))
        else:
            checks.append(run_case(cases[name], stage))
    contract = AcceptanceContract(work_item_id=manifest["ticket_id"], source_channel="relay",
                                  assertions=tuple(manifest["acceptance_checks"]),
                                  invariants=tuple(manifest["restrictions"]), contract_hash=manifest["approval"])
    diff = patch.decode(errors="replace")
    audit = verify_patch_blindly(original_request=manifest["request"], contract=contract, git_diff=diff,
                                 test_passed=all(c["status"] in ("passed", "not_applicable") for c in checks))
    checks.append(dict(assertion="blind audit", status="passed" if audit["approved_for_qa"] else "failed",
                       findings=audit["findings"], evidence=audit["evidence_hash"]))
    packet = dict(request=manifest["request"], contract=contract.as_dict(), interfaces=manifest["interface_contract"],
                  shard_interfaces={s["worker_id"]: s["interface_contract"] for s in suite["plan"]["shards"]},
                  excluded_reviewers=[s["worker_id"] for s in suite["plan"]["shards"]],
                  tree=manifest["tree"], diff=diff, evidence=list(checks), source=stage)
    for category in sorted(reviews):
        views = suite.get("views", []) if category == "visual" else [None]
        if not views:
            checks.append(dict(assertion=category, status="unavailable", finding="missing state and viewport matrix"))
            continue
        for view in views:
            checks.append(independent_review(reviewers.get(category), category, packet, view=view))
    if _git(stage, "write-tree").decode().strip() != manifest["tree"] or _git(stage, "diff", "--name-only"):
        raise ValueError("review changed the candidate")
    checks.append(rehearse_reverse(stage, patch, manifest["base"]))
    return checks


def read_artifact(key):
    data = cas.get_bytes(key)
    if data is None or hashlib.sha256(data).hexdigest() != key:
        raise ValueError("missing or corrupt evidence")
    return data


def replay(root, proof, reviewers=None):
    """Rebuild from the pinned base and content store without trusting prior verdicts."""
    suite = json.loads(read_artifact(proof["cases"]))
    patch = read_artifact(proof["patch"])
    candidate = proof["candidate"]
    if digest(suite) != candidate["suite"] or proof["patch"] != candidate["patch_sha256"]:
        raise ValueError("evidence digest mismatch")
    with _checkout(root, candidate["base"]) as stage:
        _git(stage, "apply", "--index", "-", data=patch)
        if (_git(stage, "write-tree").decode().strip() != candidate["tree"]
                or _changes(stage, candidate["base"], candidate["touched_files"]) != candidate["touched_files"]):
            raise ValueError("candidate tree mismatch")
        return evaluate(stage, candidate, patch, suite, reviewers or {})


class VerificationGate:
    """Coordinator boundary. versions() reads current policy, checks and dependency revisions."""

    def __init__(self, scheduler, policy, versions, *, enabled=False):
        self.scheduler = scheduler
        self.policy = policy
        self.budget = budget_for(scheduler, policy)
        self.versions = versions
        self.enabled = enabled

    def _environment(self):
        versions = self.versions()
        if not all(versions.get(k) for k in ("policy", "dependencies", "checks")):
            raise ValueError("incomplete verification versions")
        return json.loads(json.dumps(dict(versions=versions, system=platform.platform(),
                                          python=platform.python_version(), path=os.defpath, locale="C")))

    def _candidate(self, token):
        from distr.core.workflow.relay_engine import relay_approval, RelayPlan, RelayShard

        if not self.scheduler.validate_attempt(token):
            raise ValueError("stale base, input or attempt")
        manifest, patch = self.budget.candidate(token["attempt"])
        suite = locked_suite(self.budget, self.policy.verification_suite)
        plan = dict(suite["plan"])
        plan["shards"] = [RelayShard(**s) for s in plan["shards"]]
        approval = relay_approval(RelayPlan(**plan), self.policy)
        if (manifest["suite"] != self.policy.verification_suite or manifest["approval"] != approval
                or token["spec"]["relay_approval"] != approval or manifest["attempt"] != token["attempt"]
                or manifest["generation"] != token["generation"] or manifest["ticket_id"] != token["ticket_id"]
                or manifest["input_version"] != token["version"]
                or manifest["digest"] != digest({k: v for k, v in manifest.items() if k != "digest"})
                or hashlib.sha256(patch).hexdigest() != manifest["patch_sha256"]
                or manifest["base"] != _git(self.scheduler.root, "rev-parse", "HEAD").decode().strip()):
            raise ValueError("candidate or approval changed")
        return manifest, patch, suite

    def history(self, ticket):
        with self.budget._write() as db:
            rows = db.execute("SELECT id,state,body FROM relay_proofs WHERE repo=? AND ticket=? ORDER BY seq",
                              (self.scheduler.repo, str(ticket))).fetchall()
        return [dict(id=key, state=state, evidence=json.loads(body)) for key, state, body in rows]

    def verify(self, token, *, reviewers=None):
        if not self.enabled:
            return {"state": "manual_review", "verified": False}
        manifest, patch, suite = self._candidate(token)
        reservation = token["attempt"] + ":verification"
        calls = self.budget.receipt(token["attempt"])["calls"]
        if not any(c["call_id"] == reservation and c["max_microusd"] == self.policy.verification_microusd
                   and (c["outcome"] is None or c["outcome"].get("status") == "local_verification") for c in calls):
            raise ValueError("verification budget unavailable")
        proof = dict(candidate=manifest, environment=self._environment(), cases=cas.put_json(suite)[0],
                     thread=manifest["chat_id"], board=token["spec"].get("board_id"),
                     verification_cost_microusd=0, reservation=reservation,
                     patch=cas.put_bytes(patch), run=uuid.uuid4().hex, started=self.scheduler.clock())
        with self.budget._write() as db:
            args = (self.scheduler.repo, token["ticket_id"])
            db.execute("""UPDATE relay_proofs SET state='superseded' WHERE repo=? AND ticket=?
                          AND state IN ('verified','verifying','blocked')""", args)
            db.execute("INSERT INTO relay_proofs(repo,ticket,attempt,id,state,body) VALUES (?,?,?,?,?,?)",
                       (*args, token["attempt"], proof["run"], "verifying", json.dumps(proof)))
        rows = []
        try:
            rows = replay(self.scheduler.root, proof, reviewers)
            if self._environment() != proof["environment"] or self._candidate(token)[0] != manifest:
                raise ValueError("inputs changed during verification")
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
            rows.append(dict(assertion="candidate integrity", status="unavailable", finding=str(exc)))
        proof.update(checks=rows, finished=self.scheduler.clock())
        verified = self.enabled and bool(rows) and all(
            c["status"] == "passed" or (c["status"] == "not_applicable" and c.get("decision")) for c in rows)
        state = "verified" if verified else "blocked"
        key = cas.put_json(proof)[0]
        from distr.core.state_store.recorder import current_recorder
        recorder = current_recorder()
        if recorder:
            recorder.record_verify(["relay", "verify", token["attempt"]], passed=verified, output=key)
        self.budget.settle(reservation, 0, status="local_verification")
        with self.budget._write() as db:
            if not db.execute("""UPDATE relay_proofs SET id=?,state=?,body=?
                    WHERE id=? AND state='verifying'""",
                    (key, state, json.dumps(proof), proof["run"])).rowcount:
                raise ValueError("verification superseded")
        return dict(id=key, state=state, verified=verified, evidence=proof, landed=False)

    def handoff(self, token, receipt):
        if not self.enabled:
            raise ValueError("manual review required")
        history = self.history(token["ticket_id"])
        if not history or history[-1]["id"] != receipt or history[-1]["state"] != "verified":
            raise ValueError("missing, superseded or unverified receipt")
        try:
            proof = json.loads(read_artifact(receipt))
            if (proof != history[-1]["evidence"] or proof["environment"] != self._environment()
                    or self._candidate(token)[0] != proof["candidate"]):
                raise ValueError("receipt invalidated")
            for key in [proof["patch"], proof["cases"]] + [c["screenshot"] for c in proof["checks"] if "screenshot" in c]:
                read_artifact(key)
        except (ValueError, KeyError):
            with self.budget._write() as db:
                db.execute("UPDATE relay_proofs SET state='superseded' WHERE id=? AND state='verified'", (receipt,))
            raise
        return proof

    def land(self, token, receipt, *, authorize):
        """Separate trusted authority must approve this exact receipt at handoff."""
        from distr.core.workflow.swarm_merge import apply_verified_patch

        with self.scheduler._transaction() as (jobs, _, _):
            if jobs[token["ticket_id"]].get("charter"):
                raise PermissionError("milestone candidate requires combined approval")
        proof = self.handoff(token, receipt)
        if not callable(authorize) or authorize(receipt, proof["candidate"]["tree"]) is not True:
            raise PermissionError("separate landing approval required")
        candidate = self.handoff(token, receipt)["candidate"]
        patch = read_artifact(proof["patch"])

        def apply(db):
            if (not self.enabled or self._environment() != proof["environment"]
                    or db.execute("SELECT 1 FROM relay_paused_v1 WHERE repo=?", (self.scheduler.repo,)).fetchone()
                    or not db.execute("UPDATE relay_proofs SET state='landed' WHERE id=? AND state='verified'",
                                      (receipt,)).rowcount):
                raise ValueError("landing disabled, paused or superseded")
            apply_verified_patch(self.scheduler.root, candidate["base"], candidate["tree"], patch)

        return self.scheduler._finish(token, "verified", receipt, candidate["touched_files"], before_accept=apply)
