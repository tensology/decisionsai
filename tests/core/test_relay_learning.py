"""Offline Phase 8 acceptance. Synthetic costs never count as real-world savings."""
import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest

from distr.core.evals.learning import evaluate
from distr.core.evals.learning_reserve import supplement
from distr.core.trust.earned_autonomy import EarnedAutonomyStore
from distr.core.trust.independent import VerificationGate, prepare_verification
from distr.core.trust.relay_learning import LearningScope, BASE
from distr.core.trust.relay_ledger import RelayCostLedger
from distr.core.workflow.relay_engine import (
    AdaptivePolicy, RelayPlan, RelayShard, relay_approval, run_adaptive_relay,
)
from tests.core.test_adaptive_relay import route, response, USD
from tests.core.test_independent_relay import queue, case

SCOPE = LearningScope("9", "logic", "routine", "mac-local", "v1", simulation=True)
CASES = supplement()


@pytest.fixture
def store(tmp_path):
    with EarnedAutonomyStore(tmp_path / "queue.db") as ledger:
        yield ledger


def archive(name, data):
    if os.getenv("LEARNING_EVIDENCE"):
        (Path(os.environ["LEARNING_EVIDENCE"]) / name).write_text(json.dumps(data, indent=2) + "\n")


def propose(store, change=None, scope=SCOPE):
    return store.propose(scope, change or {"route": "small:v2"}, maximum=9000,
                         objective="reduce total paired spend at equal verified quality")


def runner(fault=None):
    def run(packet, policy, limit):
        assert set(packet) == {"id", "request", "scope", "check", "read_only"}
        assert "expected" not in str(packet) and limit == 150
        challenger = policy != BASE
        index = int(packet["id"][1:])
        uid = packet["id"] + policy["version"]
        event = dict(attempt=uid, settlement="settled-" + uid, receipt="proof-" + uid,
                     status="verified", cost_microusd=(78 + index % 5 if challenger else 100) + index % 4,
                     human_seconds=index % 3, defects_14d=0, critical_miss=False, basis="simulated")
        if challenger:
            if fault == "uncertain":
                event["cost_microusd"] = 30 if index % 2 else 130
            if index % 30 == 0:
                if fault == "critical":
                    event.update(critical_miss=True, defects_14d=1)
                if fault == "missing":
                    event["cost_microusd"] = None
                if fault == "failure":
                    event.pop("defects_14d")
                    event.pop("receipt")
                    event["status"] = "failed"
                if fault == "over":
                    event["cost_microusd"] = 151
                if fault == "human":
                    event.pop("human_seconds")
                if fault == "retry":
                    return [dict(attempt="earlier", settlement="retry", status="abandoned",
                                 cost_microusd=60, human_seconds=5, critical_miss=False), event]
        return [event]
    return run


def test_rejection_replenish_qualification(store):
    first = propose(store, {"route": "risky:v1"})
    with pytest.raises(ValueError, match="replenish"):
        evaluate(store, first, CASES[:29], runner())
    rejected = evaluate(store, first, CASES[:30], runner("critical"))
    assert rejected["savings"] > .15 and "new critical miss" in rejected["reasons"]
    with pytest.raises(ValueError):
        store.pilot(first, ["41"], human="operator", authorize=lambda *_: True)
    second = propose(store)
    with pytest.raises(ValueError, match="exposed"):
        evaluate(store, second, CASES[:30], runner())
    passed = evaluate(store, second, CASES[30:], runner())
    assert passed["qualified"] and passed["savings_ci95"][0] >= .15
    assert passed["candidate"]["verified_outcomes"] == passed["matched"] == 30
    assert store.policy_for(SCOPE, "41") == BASE
    for human, tickets, approved in [("", ["41"], True), ("op", ["41"], False), ("op", ["x"]*6, True)]:
        with pytest.raises(ValueError):
            store.pilot(second, tickets, human=human, authorize=lambda *_: approved)
    archive("shadow.json", [dict(id=r[0], state=r[1], plan=json.loads(r[2]), packets=json.loads(r[3]),
                                 evidence=json.loads(r[4])) for r in store.conn.execute(
        "SELECT id,state,plan,packet_set,results FROM learning_trials ORDER BY rowid")])


@pytest.mark.parametrize("fault", ["missing", "uncertain", "failure", "over", "human", "retry"])
def test_veto(store, fault):
    key = propose(store)
    if fault == "over":
        with pytest.raises(ValueError, match="quote"):
            evaluate(store, key, CASES[:30], runner(fault))
        with pytest.raises(ValueError, match="exposed"):
            evaluate(store, propose(store), CASES[:30], runner())
        return
    report = evaluate(store, key, CASES[:30], runner(fault))
    assert not report["qualified"]
    if fault == "missing":
        assert report["savings"] is None and report["total_microusd"] is None
    if fault == "uncertain":
        assert report["savings"] > .15 > report["savings_ci95"][0]
    if fault == "retry":
        assert report["candidate"]["attempts"] == 31 and report["candidate"]["first_pass_rate"] < 1


@pytest.mark.parametrize("change", [{"route": "x", "context": "omit_retry_detail"},
                                    {"cap_microusd": "999"}, {"authority": "land"}, {"skip": "required"}])
def test_no_authority_changes(store, change):
    with pytest.raises(ValueError):
        propose(store, change)


def pilot(store, change=None):
    key = propose(store, change)
    assert evaluate(store, key, CASES[30:], runner())["qualified"]
    store.pilot(key, ["41", "43"], human="test operator", authorize=lambda trial, digest: trial == key and bool(digest))
    assert store.policy_for(SCOPE, "42") == BASE
    assert store.policy_for(replace(SCOPE, simulation=False), "41") == BASE


def dispatch(queue, ticket="41", value=2):
    plan = RelayPlan(ticket, "9", "Increase value", [RelayShard("worker", "builder", "edit",
                     ("app.py",), "logic")], "frozen", ["behaviour", "regression"])
    policy = AdaptivePolicy("account", 25*USD, 3*USD, ("local",), ("base:v1", "small:v2"), learning=SCOPE)
    policy = prepare_verification(queue, plan, policy, lambda _: dict(version="1", cases=[
        case("behaviour", "import app; print(app.VALUE)", "2"),
        case("regression", "import app; print(app.VALUE > 0)", "True")]))
    queue.enqueue([dict(ticket_id=ticket, project_id=9, acceptance_checks=plan.acceptance_checks,
                        relay_approval=relay_approval(plan, policy), file_scope=["app.py"], interface_contract="frozen")])
    token = queue.take(ticket)
    seen = []

    def build(payload, **kw):
        seen.append((kw["model"], sorted(payload)))
        return response(kw, edits={"app.py": f"VALUE = {value}\n"})

    result = run_adaptive_relay(chat_id=7, scheduler=queue, token=token, plan=plan, policy=policy,
                                routes=[route(build, "base:v1"), replace(route(build, "small:v2"),
                                                                        expected_microusd=2*USD)])
    if result["ok"]:
        gate = VerificationGate(queue, policy, lambda: dict(policy="1", checks="1", dependencies="1"), enabled=True)
        proof = gate.verify(token)
        assert proof["verified"] == (value == 2)
        assert proof["evidence"]["candidate"]["policy_version"] == result["policy_version"]
        queue.release(token)
    return result, seen


def test_policy_rollback_and_receipt(queue, store, tmp_path):
    pilot(store)
    result, seen = dispatch(queue)
    assert result["ok"] and seen[0][0] == "small:v2"
    original = store.history("9")[0]
    assert original["receipt"] and original["cost_microusd"] == USD
    store.teach(SCOPE, "logic", "retire me", attempt=result["attempt"], confidence=.9, expires=time.time()+90)
    assert store.policy_for(SCOPE, "43") != BASE
    store.rollback(SCOPE, "pilot stopped")
    assert not store.lessons(SCOPE, permitted={"logic"})
    current, seen = dispatch(queue, "43")
    assert current["policy_version"] == BASE["version"] and seen[0][0] == "base:v1"
    with RelayCostLedger(tmp_path/"cost.db") as costs:
        rows = costs.project_scorecard("9", autonomy_db_path=str(queue.db_path))["verified_history"]
    assert len(rows) == 2 and rows[1]["calls"] == original["calls"]
    assert rows[1]["policy"]["version"] == result["policy_version"]
    assert rows[1]["calls"][-1]["model"] == "small:v2"
    assert original["receipt"] in [p["id"] for p in VerificationGate(
        queue, AdaptivePolicy("account", 25*USD, 3*USD, ("local",), ("base:v1",)), lambda: {}).history("41")]
    archive("rollback.json", dict(original=original, after=rows))


def test_lesson_scope_and_corrections(queue, store, monkeypatch):
    result, _ = dispatch(queue)
    args = dict(attempt=result["attempt"], confidence=.8, expires=time.time()+30)
    for message in ("old", "current"):
        store.teach(SCOPE, "logic", message, **args)
    allowed = {"logic"}
    assert [r["text"] for r in store.lessons(SCOPE, permitted=allowed)] == ["current"]
    assert not store.lessons(SCOPE, permitted={"unrelated"})
    for field in ("project", "category", "risk", "environment", "interface"):
        assert not store.lessons(replace(SCOPE, **{field:"other"}), permitted=allowed)
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: args["expires"] + 1)
        assert not store.lessons(SCOPE, permitted=allowed)
    store.follow_up(SCOPE, result["attempt"], kind="correction", evidence="fix-1")
    store.follow_up(SCOPE, result["attempt"], kind="critical", evidence="issue-2")
    assert len(store.history("9")[0]["followup"]) == 2
    assert not store.lessons(SCOPE, permitted=allowed)
    assert not store.recommendations(SCOPE)


@pytest.mark.parametrize("change", [{"route":"unapproved"}, {"regression":"missing"},
                                    {"context":"omit_retry_detail"}, {"regression":"regression"}])
def test_runtime_bounds(queue, store, change):
    pilot(store, change)
    result, seen = dispatch(queue)
    if next(iter(change.values())) in ("unapproved", "missing"):
        assert not result["ok"] and not seen
    else:
        assert result["ok"]
        assert ("previous_failure" in seen[0][1]) == ("context" not in change)
        assert "checks" in seen[0][1]


def test_unverified_cannot_teach(queue, store):
    result, _ = dispatch(queue, value=0)
    assert store.history("9")[0]["status"] == "blocked"
    with pytest.raises(ValueError):
        store.teach(SCOPE, "logic", "bad", attempt=result["attempt"], confidence=1, expires=time.time()+90)


def test_synthetic_cannot_promote_live(store):
    key = propose(store, scope=replace(SCOPE, simulation=False))
    with pytest.raises(ValueError, match="verifier"):
        evaluate(store, key, CASES[:30], runner())
    with pytest.raises(ValueError, match="unverified observation"):
        evaluate(store, key, CASES[:30], runner(), verify_observation=lambda *_: True)


def test_reserved_family_replay_and_stale_approval(store):
    key = propose(store)
    for field, value in [("family", "billing"), ("id", "E01"), ("request", CASES[1]["request"])]:
        with pytest.raises(ValueError, match="holdout"):
            evaluate(store, key, [dict(CASES[0], **{field:value}), *CASES[1:30]], runner())
    evaluate(store, key, CASES[:30], runner())
    pilot(store)
    with pytest.raises(ValueError, match="stale"):
        store.pilot(key, ["41"], human="operator", authorize=lambda *_: True)


def test_lesson_recommendations_are_scoped_and_advisory(queue, store):
    result, _ = dispatch(queue)
    allowed = {"context:omit_retry_detail", "regression:timezone boundary"}
    for topic in allowed:
        store.teach(SCOPE, topic, "local lesson", attempt=result["attempt"], confidence=.95, expires=time.time()+30)
    assert not store.recommendations(SCOPE)
    suggestions = store.recommendations(SCOPE, permitted=allowed)
    assert {"regression":"timezone boundary"} in suggestions and {"context":"omit_retry_detail"} in suggestions
    assert store.policy_for(SCOPE, "41") == BASE
    store.invalidate(SCOPE)
    assert not store.recommendations(SCOPE, permitted=allowed)


def test_phase7_loser_charges_joined(queue, store, monkeypatch):
    from tests.core import test_strategy_comparison as comparison
    monkeypatch.setattr(comparison, "AdaptivePolicy", lambda *a, **kw: AdaptivePolicy(*a, **kw, learning=SCOPE))
    ctx = comparison.setup_run(queue, comparison.config(), cap=11*USD)
    result = run_adaptive_relay(**ctx, routes=comparison.adapters([], (0, 2, 2)),
                                comparison_context=dict(choose=comparison.choose, capacity=2))
    assert result["ok"], result
    gate = VerificationGate(queue, ctx["policy"], lambda: dict(policy="1", checks="1", dependencies="1"), enabled=True)
    proof = gate.verify(ctx["token"])
    assert proof["verified"]
    assert proof["evidence"]["candidate"]["actual_models"][-1] == "better"
    row = store.history("9")[0]
    assert row["cost_microusd"] == 3*USD
    assert [r["selected"] for r in row["alternatives"]] == [False, True, False]
    assert row["receipt"] == proof["id"]
    archive("alternatives.json", row)


def test_savings_advice_requires_dense_complete_history(store, monkeypatch):
    history = []
    monkeypatch.setattr(store, "history", lambda *a, **kw: history)
    for model, cost in (("base:v1", 100), ("small:v2", 70)):
        for i in range(30):
            assert store.recommendations(SCOPE) == []
            history.append(dict(calls=[dict(model=model)], cost_microusd=cost, status="verified",
                                receipt=f"{model}-{i}", followup=[]))
    assert store.recommendations(SCOPE) == [{"route":"small:v2"}]
    history[-1]["cost_microusd"] = None
    assert not store.recommendations(SCOPE)
    history[-1].update(cost_microusd=70, followup=[{"kind":"critical"}])
    assert not store.recommendations(SCOPE)
    history[-1].update(followup=[], receipt=None, status="abandoned")
    assert not store.recommendations(SCOPE)


def test_live_receipt_verifier_veto(store):
    key = propose(store, scope=replace(SCOPE, simulation=False))
    from distr.core.evals.engineering_baseline import digest

    def adapter(packet, policy, limit):
        event = runner()(packet, policy, limit)[0]
        event.update(basis="observed", actual_model="test", policy_version=policy["version"],
                     contract_digest=digest(packet))
        return [event]

    with pytest.raises(ValueError, match="unverified observation"):
        evaluate(store, key, CASES[:30], adapter, verify_observation=lambda *_: False)
    assert store.policy_for(replace(SCOPE, simulation=False), "41") == BASE
