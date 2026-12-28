"""Phase 7 isolated strategy comparisons. No network, model providers or publishing."""
import json
import threading
from dataclasses import replace

import pytest

from distr.core.trust.independent import VerificationGate, prepare_verification, digest
from distr.core.trust.relay_budget import RelayBudget
from distr.core.workflow.relay_engine import (
    AdaptivePolicy, ComparisonPolicy, RelayPlan, RelayShard, relay_approval, run_adaptive_relay,
)
from distr.core.workflow.strategy_comparison import expire_artifacts, qualify, rank
from tests.core.test_adaptive_relay import git, response, route, USD
from tests.core.test_independent_relay import queue, case

OPTIONS = (("minimal", "planner", "cheap"), ("extension", "planner", "better"),
           ("long_term", "planner", "third"))


def config(**kwargs):
    return replace(ComparisonPolicy("logic", "repeated_failure", "Which approach avoids rework?",
                                    "cheap", OPTIONS, 20*USD, 15*USD, (1, 2, 1), 2, 60), **kwargs)


def setup_run(queue, cfg, *, cap=20*USD, experiment=None, sensitive=False):
    policy = AdaptivePolicy("pilot", cap, 5*USD, ("local",), ("cheap", "better", "third"), comparison=cfg)
    plan = RelayPlan("7", "9", "Increase the value", [RelayShard("edit", "engineer", "change", ("app.py",), "logic")],
                     "must preserve VALUE", ["behaviour", "regression"], is_sensitive=sensitive)
    cases = [case("behaviour", "import app; print(app.VALUE)", "2"),
             case("regression", "import app; print(type(app.VALUE).__name__)", "int")]
    policy = prepare_verification(queue, plan, policy, lambda _: dict(version="1", cases=cases,
                                                                     experiment_case=experiment))
    queue.enqueue([dict(ticket_id="7", project_id=9, file_scope=["app.py"], restrictions=["stay local"],
                        acceptance_checks=plan.acceptance_checks, interface_contract=plan.frozen_contracts,
                        relay_approval=relay_approval(plan, policy))])
    return dict(chat_id=2, scheduler=queue, token=queue.take(), plan=plan, policy=policy)


def adapters(calls, values=(2, 2, 2), *, barrier=None, mutate=None):
    def plan(packet, **kw):
        calls.append(packet)
        p = dict(approach=packet["strategy"], impact="one module", reuse="existing value",
                 migration_risk="none", reversibility="revert constant", test_strategy="run both checks",
                 implementation_microusd=USD, contract=packet["contract"], restrictions=packet["restrictions"],
                 checks=packet["checks"], paths=["app.py"], experiment={"app.py": "VALUE = 2\n"})
        if mutate:
            mutate(p)
        return response(kw, proposal=p, cost_microusd=0)

    def build(packet, **kw):
        calls.append(packet)
        index = ["cheap", "better", "third"].index(kw["model"])
        if barrier:
            barrier.wait(timeout=5)
            assert packet["files"] == {"app.py": "VALUE = 1\n"}
        return response(kw, edits={"app.py": f"VALUE = {values[index]}  # option {index}\n"},
                        cost_microusd=(index + 1)*USD)

    return [replace(route(plan, "planner", "planning"), max_microusd=0, expected_microusd=0),
            *[route(build, name) for name in ("cheap", "better", "third")]]


def choose(rows):
    return min(rows, key=lambda r: r["score"])["digest"]


def test_concurrent_cap_losers_and_only_one_handoff(queue, monkeypatch):
    from distr.core.workflow import adaptive_relay
    stores = []
    original = adaptive_relay.SwarmBlackboard

    def track_store(path):
        board = original(path)
        stores.append(board.path)
        return board

    monkeypatch.setattr(adaptive_relay, "SwarmBlackboard", track_store)
    ctx = setup_run(queue, config(), cap=11*USD, sensitive=True)
    calls, reviews = [], []

    def inspect(packet, **kw):
        assert not any(label in str(packet) for label in ("cheap", "planner", "better", "third"))
        reviews.append(packet["tree"])
        return dict(status="passed", reviewer="independent", tree=packet["tree"], finding="valid")

    def select(rows):
        assert len(rows) == 1
        assert "cheap" not in str(rows) and "better" not in str(rows)
        assert not git(queue.root, "status", "--porcelain")
        assert queue.take() is None
        with pytest.raises(KeyError):
            RelayBudget(queue.db_path, "pilot", 11*USD).candidate(ctx["token"]["attempt"])
        return choose(rows)

    outcome = run_adaptive_relay(**ctx, routes=adapters(calls, (0, 2, 2), barrier=threading.Barrier(2)),
                                 comparison_context=dict(capacity=2, choose=select, reviewers={"security": inspect}))
    assert outcome["status"] == "staged", outcome
    decision = outcome["comparison"]
    cheap, winner, third = decision["options"]
    assert not cheap["passed"] and cheap["cost_microusd"] == USD
    assert decision["selected"] == outcome["candidate"]["digest"] == winner["digest"]
    assert "reserve" in third["reason"] and len(reviews) == 2
    assert len(calls) == 4 and calls[0]["files"] == calls[1]["files"]
    assert len(set(stores)) == 2 and all(not path.exists() for path in stores)
    assert outcome["receipt"]["reserved_microusd"] == 5*USD
    assert outcome["receipt"]["spent_microusd"] == 3*USD
    assert len(outcome["receipt"]["calls"]) == 5
    budget = RelayBudget(queue.db_path, "pilot", 11*USD)
    with budget._write() as db:
        assert db.execute("SELECT count(*) FROM relay_candidates").fetchone()[0] == 1
        assert db.execute("SELECT digest FROM relay_unused").fetchone()[0] == cheap["digest"]
    assert not expire_artifacts(budget, queue.clock())
    assert expire_artifacts(budget, queue.clock() + 61) == 1
    with budget._write() as db:
        assert json.loads(db.execute("SELECT decision FROM relay_experiments").fetchone()[0]) == decision
    gate = VerificationGate(queue, ctx["policy"], lambda: dict(policy="1", checks="1", dependencies="1"), enabled=True)
    assert gate.verify(ctx["token"], reviewers={"security": inspect})["verified"]
    assert not git(queue.root, "status", "--porcelain")


@pytest.mark.parametrize("cfg", [config(trigger="routine"), config(expected_value_microusd=1), config(cap_microusd=USD)])
def test_routine_or_unaffordable_uses_only_baseline(queue, cfg):
    calls = []
    report = run_adaptive_relay(**setup_run(queue, cfg), routes=adapters(calls))
    assert report["ok"] and len(calls) == 1 and report["comparison"]["mode"] == "single"


def test_no_verification_no_spend(queue):
    calls = []
    report = run_adaptive_relay(**setup_run(queue, config(), cap=4*USD), routes=adapters(calls))
    assert not calls and not report["ok"]


def test_all_fail_no_candidate(queue):
    ctx = setup_run(queue, config())
    report = run_adaptive_relay(**ctx, routes=adapters([], (3, 4, 5)), comparison_context=dict(choose=choose))
    assert not report["ok"] and report["comparison"]["selected"] is None
    assert report["receipt"]["spent_microusd"] == 6*USD
    with pytest.raises(KeyError):
        RelayBudget(queue.db_path, "pilot", 20*USD).candidate(ctx["token"]["attempt"])


def test_isolated_probe_and_proposal_constraints(queue):
    ctx = setup_run(queue, config(), experiment=case("small", "import app; print(app.VALUE)", "2"))
    calls = []

    def change(p):
        if p["approach"] == "minimal":
            p["paths"] = ["outside.py"]
        if p["approach"] == "long_term":
            p["experiment"] = {"app.py": "VALUE = 9\n"}

    outcome = run_adaptive_relay(**ctx, routes=adapters(calls, mutate=change), comparison_context=dict(choose=choose))
    a, b, c = outcome["comparison"]["options"]
    assert "scope" in a["reason"] and b["passed"] and c["experiment"]["status"] == "failed"
    assert len(calls) == 4 and calls[-1]["files"]["app.py"] == "VALUE = 1\n"


def test_manual_selection_required_without_category_proof(queue):
    report = run_adaptive_relay(**setup_run(queue, config()), routes=adapters([]))
    assert not report["ok"] and "manual" in report["reason"]
    assert report["comparison"]["recommended"] and not report["comparison"]["automatic"]


def test_rank_invariant_and_ties():
    rows = [dict(digest=k, passed=k != "invalid", performance=n, maintenance=n, cost_microusd=n)
            for k, n in [("first", 3), ("invalid", 0), ("second", 1)]]
    assert rank(rows, (1, 1, 1)) == rank(rows[::-1], (1, 1, 1)) == "second"
    assert rank([dict(rows[-1], digest="draw"), rows[-1]], (1, 1, 1)) is None


def observations():
    def group(label, cost):
        return [dict(category="logic", outcome=str(i), contract_digest=f"case-{i}",
                     attempt=label + str(i), settlement=label + str(i), receipt=label + str(i),
                     status="verified", cost_microusd=cost, elapsed_ms=50, defects_14d=0,
                     basis="observed", split="development", budget_microusd=100) for i in range(10)]
    return dict(baseline=group("single", 30), alternatives=group("compare", 20))


def test_automatic_requires_exact_category_evidence(queue):
    evidence = observations()
    assert qualify("logic", **evidence)["automatic"]
    assert not qualify("different", **evidence)["automatic"]
    ctx = setup_run(queue, config(evidence_digest=digest(evidence), options=OPTIONS[:2]))
    result = run_adaptive_relay(**ctx, routes=adapters([]), comparison_context=dict(evidence=evidence))
    assert result["comparison"]["automatic"] and result["ok"]
    assert result["candidate"]["digest"] == result["comparison"]["recommended"]


@pytest.mark.parametrize("fault", ["budget", "quality", "unobserved", "time", "fixture", "few", "held_out"])
def test_category_veto(fault):
    evidence = observations()
    after = evidence["alternatives"]
    if fault == "budget":
        after[0]["cost_microusd"] = 101
    elif fault == "quality":
        after[0]["defects_14d"] = 1
    elif fault == "unobserved":
        del after[0]["defects_14d"]
    elif fault == "time":
        for row in after:
            row["cost_microusd"] = 30
    elif fault == "fixture":
        after[0]["basis"] = "fixture"
    elif fault == "few":
        after.pop()
        evidence["baseline"].pop()
    else:
        after[0]["split"] = "held_out"
    assert not qualify("logic", **evidence)["automatic"]


def test_rollback_and_cancel(queue):
    ctx = setup_run(queue, config())
    stop = threading.Event()
    calls = []
    report = run_adaptive_relay(**ctx, cancelled=stop, routes=adapters(calls, mutate=lambda p: stop.set()))
    assert report["status"] == "cancelled" and not report["ok"]
    assert len(calls) == 1 and report["comparison"]["selected"] is None
    assert report["receipt"]["reserved_microusd"] == 0
    assert not git(queue.root, "status", "--porcelain")


def test_disable_keeps_one_approved_route(queue):
    calls = []
    report = run_adaptive_relay(**setup_run(queue, config()), routes=adapters(calls),
                                comparison_context={"enabled": False})
    assert report["ok"] and len(calls) == 1 and report["comparison"]["mode"] == "single"


def test_revocation_during_choice_prevents_publication(queue):
    ctx = setup_run(queue, config(options=OPTIONS[:2]))

    def revoke(rows):
        queue.cancel("7")
        return choose(rows)

    result = run_adaptive_relay(**ctx, routes=adapters([]), comparison_context=dict(choose=revoke))
    assert not result["ok"] and result["receipt"]["reserved_microusd"] == 0
    with pytest.raises(KeyError):
        RelayBudget(queue.db_path, "pilot", 20*USD).candidate(ctx["token"]["attempt"])


def test_duplicate_or_expensive_plans_dont_build(queue):
    def alter(proposal):
        if proposal["approach"] == "long_term":
            proposal["approach"] = "MINIMAL"
        elif proposal["approach"] == "extension":
            proposal["implementation_microusd"] = 30*USD

    calls = []
    result = run_adaptive_relay(**setup_run(queue, config()), routes=adapters(calls, mutate=alter),
                                comparison_context=dict(choose=choose))
    assert result["ok"] and len(calls) == 4
    assert "benefit" in result["comparison"]["options"][1]["reason"]
    assert "duplicate" in result["comparison"]["options"][2]["reason"]


def test_matched_contract_changes_are_rejected():
    evidence = observations()
    evidence["alternatives"][1]["contract_digest"] = "new scope"
    with pytest.raises(ValueError, match="different outcome"):
        qualify("logic", **evidence)


def test_local_planning_adapter_is_bounded(monkeypatch):
    from distr.core.workflow import relay_adapters
    requests = []
    class Loopback:
        status = 200

        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 11434)

        def request(self, method, path, data, headers):
            requests.append((path, json.loads(data)))

        def getresponse(self):
            return self

        def read(self, limit):
            if requests[-1][0] == "/api/show":
                return b'{"model_info":{"local":true}}'
            return json.dumps(dict(model="local-test", eval_count=12, message=dict(
                content=json.dumps({"proposal": {"approach": "reuse"}})))).encode()

        def close(self):
            pass

    monkeypatch.setattr(relay_adapters.http.client, "HTTPConnection", Loopback)
    route = relay_adapters.local_ollama_route("local-test", "planning", output_limit=128)
    result = route.invoke(dict(strategy="extension", question="How to share code?"),
                          model=route.model, destination=route.destination, call_id="fixture",
                          max_output_tokens=route.max_output_tokens, max_microusd=0)
    assert result["ok"] and result["proposal"]["approach"] == "reuse"
    assert requests[-1][1]["options"]["num_predict"] == 128
    assert "migration_risk" in requests[-1][1]["messages"][0]["content"]
