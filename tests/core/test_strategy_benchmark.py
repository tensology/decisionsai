"""Matched development replay. Deterministic fixture adapters, real Git and Phase 4 checks.

Set RELAY_COMPARISON_EVIDENCE to retain the JSON report. No held-out families,
live provider calls, landing, or synthetic attribution of human or release data.
"""
import json
import os
import time
from dataclasses import replace
from pathlib import Path

from distr.core.evals.engineering_baseline import MANIFEST, development_cases, worker_input
from distr.core.trust.independent import VerificationGate, digest, prepare_verification
from distr.core.workflow.durable_scheduler import DurableScheduler
from distr.core.workflow.relay_engine import (
    AdaptivePolicy, RelayPlan, RelayShard, relay_approval, run_adaptive_relay,
)
from distr.core.workflow.strategy_comparison import qualify
from tests.core.test_adaptive_relay import git, response, route, USD
from tests.core.test_independent_relay import case
from tests.core.test_strategy_comparison import config, adapters, choose, OPTIONS


# Portable function bodies and independent input/output probes for the first
# ten development requests. The Phase 0 diffs are review snippets, not programs.
FIXTURES = {
    "E01": ("x.rstrip()", "x[:len(x.rstrip())]", "' Title  '", " Title"),
    "E02": ("x.upper()", "str.upper(x)", "'aBc'", "ABC"),
    "E03": ("format(x, '.2f')", "'%.2f' % x", "12.5", "12.50"),
    "E04": ("max(1,x)", "x if x > 0 else 1", "-7", "1"),
    "E05": ("min(x,100)", "100 if x > 100 else x", "103", "100"),
    "E06": ("x+1", "sum([x,1])", "8", "9"),
    "E07": ("x.isoformat()", "x.strftime('%Y-%m-%d')", "__import__('datetime').date(2026,3,1)", "2026-03-01"),
    "E11": ("x['id']", "x.get('id')", "{'id':44}", "44"),
    "E12": ("x['cancelled']", "bool(x.get('cancelled'))", "{'cancelled':True}", "True"),
    "E13": ("x['qty']", "x.get('qty')", "{'qty':3}", "3"),
}


def execute(root, path, packet, comparing):
    queue = DurableScheduler(root, path)
    cfg = config(category="development", options=OPTIONS[:2]) if comparing else None
    policy = AdaptivePolicy("test", 20*USD, 5*USD, ("local",), ("cheap", "better"), comparison=cfg)
    scope = packet["scope"]
    minimal, extension, argument, expected = FIXTURES[packet["id"]]
    module = Path(scope[-1]).stem
    checks = [case("behaviour", f"from {module} import apply; print(repr(str(apply({argument}))))", repr(expected)),
              case("regression", f"from {module} import apply; print(callable(apply))", "True")]
    if len(scope) > 1:
        checks.append(case("integration", f"from {module} import apply; print(repr(str(apply({argument}))))", repr(expected)))
    plan = RelayPlan(packet["id"], "9", packet["request"],
                     [RelayShard("worker", "builder", packet["request"], tuple(scope), "logic")],
                     "apply(x) returns the requested value", [c["assertion"] for c in checks])
    policy = prepare_verification(queue, plan, policy, lambda _: dict(version="paired-1", cases=checks))
    queue.enqueue([dict(ticket_id=plan.ticket_id, project_id=9, file_scope=scope,
                        interface_contract=plan.frozen_contracts, acceptance_checks=plan.acceptance_checks,
                        relay_approval=relay_approval(plan, policy))])
    token = queue.take()

    def build(payload, **options):
        assert set(payload["files"]) == set(scope)
        expr = minimal if options["model"] == "cheap" else extension
        edits = {scope[0]: f"def apply(x):\n    return {expr}\n"}
        if len(scope) > 1:
            edits[scope[1]] = f"from {Path(scope[0]).stem} import apply as upstream\n" + (
                "def apply(x):\n    return upstream(x)\n")
        return response(options, edits=edits, cost_microusd=0)

    def paths(proposal):
        proposal.update(paths=scope, implementation_microusd=0)

    planner = adapters([], mutate=paths)[0]
    routes = [planner, *[replace(route(build, model), max_microusd=0, expected_microusd=0)
                         for model in ("cheap", "better")]]
    gate = VerificationGate(queue, policy, lambda: dict(checks="1", policy="1", dependencies="1"), enabled=True)
    start = time.perf_counter_ns()
    result = run_adaptive_relay(chat_id=7, scheduler=queue, token=token, plan=plan,
                                policy=policy, routes=routes, comparison_context=dict(choose=choose))
    assert result["ok"], result
    proof = gate.verify(token)
    elapsed = (time.perf_counter_ns() - start) // 1_000_000
    assert proof["verified"], proof
    if comparing:
        assert all(row["passed"] for row in result["comparison"]["options"])
        assert not result["comparison"]["automatic"]
    assert not git(root, "status", "--porcelain") and git(root, "worktree", "list").count(b"\n") == 1
    event = dict(outcome=plan.ticket_id, receipt=proof["id"], status="verified", category="development",
                 basis="fixture", split="development", budget_microusd=policy.cap_microusd,
                 settlement=token["attempt"], attempt=token["attempt"], elapsed_ms=elapsed,
                 cost_microusd=result["receipt"]["spent_microusd"],
                 contract_digest=digest([packet, checks, git(root, "rev-parse", "HEAD").decode().strip()]))
    return event, dict(event=event, packet=packet, calls=result["receipt"]["calls"],
                       comparison=result.get("comparison"), tree=result["candidate"]["tree"])


def test_ten_paired_cases(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "objects"))
    manifest = json.loads(MANIFEST.read_text())
    packets = [worker_input(c) for c in development_cases(manifest) if c["id"] in FIXTURES]
    assert len(packets) == 10
    before, after, evidence = [], [], []
    for i, packet in enumerate(packets):
        root = tmp_path / packet["id"]
        root.mkdir()
        git(root, "init", "-b", "main")
        for name in packet["scope"]:
            (root / name).write_text("pass\n")
        git(root, "add", ".")
        git(root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
            "-c", "core.hooksPath=/dev/null", "commit", "--no-gpg-sign", "-m", "paired input")
        for comparing in ([False, True] if i % 2 else [True, False]):
            event, record = execute(root, tmp_path / f"{i}-{comparing}.sqlite", packet, comparing)
            (after if comparing else before).append(event)
            evidence.append(record)
    report = qualify("development", before, after)
    assert report["matched"] == 10 and not report["automatic"]
    if os.getenv("RELAY_COMPARISON_EVIDENCE"):
        Path(os.environ["RELAY_COMPARISON_EVIDENCE"]).write_text(json.dumps(dict(
            source=digest(manifest), selected="manual", report=report, runs=evidence), indent=2) + "\n")
