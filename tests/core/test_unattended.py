"""Phase 9 coordinator drills with real Planning, SQLite, Git and isolated Python checks."""
import json
import os
from pathlib import Path

import pytest

from distr.core.planning.milestones import MilestoneCompiler
from distr.core.planning.unattended import MilestoneRun, reproduce
from distr.core.trust.independent import read_artifact
from distr.core.workflow.durable_scheduler import DurableScheduler
from distr.core.workflow.relay_engine import AdaptivePolicy
from tests.core.test_adaptive_relay import git, LOCAL, route, response, USD
from tests.core.test_independent_relay import case
from tests.core.test_milestones import env, requirement


@pytest.fixture(autouse=True)
def stable_fixture_base(monkeypatch):
    for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(key, "2026-01-01T00:00:00Z")


MODULES = {
    "signup": "def start(pay):\n    return 30 if pay(5) else 0\n",
    "renewal": "def renew(end, pay):\n    return end + 30 if end and pay(5) else end\n",
    "cancellation": "def cancel(end):\n    return 0\n",
    "restricted": "def allowed(end, day):\n    return 0 <= day < end\n",
}
JOURNEYS = {
    "signup": "assert start(pay)==30 and charges==[5] and start(decline)==0",
    "renewal": "assert renew(start(pay),pay)==60 and charges==[5,5] and renew(30,decline)==30",
    "cancellation": "assert cancel(start(pay))==0 and renew(cancel(30),pay)==0 and charges==[5]",
    "restricted": "assert allowed(30,29) and not allowed(30,30) and not allowed(cancel(30),1)",
}
SETUP = """from signup import start
from renewal import renew
from cancellation import cancel
from restricted import allowed
charges=[]
def pay(n):
    charges.append(n)
    return True
def decline(n):
    return False
"""
FLOW = """end=start(pay)
assert allowed(end,0)
end=renew(end,pay)
assert allowed(end,31)
assert not allowed(cancel(end),31)
assert charges==[5,5]
"""
REGRESSION = case("regression", "import features; print(features.enabled)", "['A', 'B']")


def archive(name, data):
    if os.getenv("MILESTONE_EVIDENCE"):
        (Path(os.environ["MILESTONE_EVIDENCE"])/name).write_text(json.dumps(data, indent=2)+"\n")


@pytest.fixture
def pilot(env, tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "evidence"))
    env.now = 1800000000
    env.online = {"mac", "linux", "verification"}
    env.authority = True
    env.calls = []
    env.price = USD
    env.queue.clock = lambda: env.now
    env.requirements = [requirement(k, outcome=JOURNEYS[k],
        depends_on=["signup"] if k in ("renewal", "cancellation") else []) for k in MODULES]
    env.save(env.requirements)
    env.suites = {k+"/main": dict(version="1", cases=[
        case("behaviour", f"import {k}; print({k}.__name__)", k), REGRESSION]) for k in MODULES}
    env.final = dict(version="1", plan=dict(shards=[]), cases=[
        case("behaviour", SETUP+"assert not allowed(start(decline),0)\nprint('ok')", "ok"),
        REGRESSION, case("integration", SETUP+FLOW+"print('ok')", "ok"),
        *[case(k+"/main", SETUP+code+"\nprint('ok')", "ok") for k, code in JOURNEYS.items()]])

    def worker(host):
        def build(packet, **options):
            assert host in env.online
            env.calls.append((host, options["call_id"]))
            name, = packet["files"]
            return response(options, edits={name: MODULES[name[:-3]]}, cost_microusd=env.price)
        return [route(build, task=t) for t in ("logic","scaffold","critical")]

    def coordinator(*, budget=20*USD, enabled=True, restart=False):
        if restart:
            env.queue = DurableScheduler(env.root, tmp_path/"project.db", clock=lambda: env.now)
            env.compiler = MilestoneCompiler(env.queue, 1, 1, enabled=True)
        return MilestoneRun(env.compiler, AdaptivePolicy("pilot", budget, USD, ("local",), (LOCAL,)),
            {host: worker(host) for host in ("mac", "linux")}, env.suites, env.final,
            versions=lambda: dict(policy="1", dependencies="1", checks="1"),
            ready=lambda host: host in env.online, authorize=lambda key, name: env.authority and key == env.approved,
            enabled=enabled)

    def sign(run, apply=False):
        c = run.charter("fixture owner", env.now + 8*3600, allow_apply=apply)
        from distr.core.trust.independent import digest
        env.approved = digest(c)
        return c

    env.create, env.sign = coordinator, sign
    yield env
    assert git(env.root, "worktree", "list").count(b"\n") == 1
    assert all(j["state"] not in ("reserved","running") for j in env.queue.status().values())


def complete(pilot, report):
    assert report["state"] == "candidate", report.get("decisions")
    assert report["receipt"] and not report["applied"] and not report["deployed"]
    assert len(pilot.calls) == len(set(pilot.calls)) == 4
    assert report["costs"]["spent_microusd"] == 4*USD and report["costs"]["reserved_microusd"] == 0
    assert len(report["costs"]["calls"]) == 8
    assert not git(pilot.root, "status", "--porcelain")
    checks = reproduce(pilot.root, report["receipt"])
    assert set(JOURNEYS) == {r["assertion"].split("/")[0] for r in checks if "/main" in r["assertion"]}
    assert all(r["status"] == "passed" for r in checks)
    assert checks[-1]["assertion"] == "reverse patch"
    return checks


def test_subscription(pilot):
    run = pilot.create()
    charter = pilot.sign(run)
    report = run.run(charter)
    checks = complete(pilot, report)
    with pytest.raises(PermissionError):
        run.apply(charter, report["receipt"], approve=lambda *_: True)
    assert run.run(charter) == report
    archive("subscription.json", dict(report=report, replay=checks))
    if os.getenv("MILESTONE_EVIDENCE"):
        from distr.core.state_store import cas
        objects = list((cas.state_dir()/"objects").glob("*/*"))
        archive("objects.json", {p.name: read_artifact(p.name).decode() for p in objects})


def test_restart_worker_outage_and_separate_apply(pilot):
    run = pilot.create()
    charter = pilot.sign(run, apply=True)
    assert run.run(charter, steps=1)["state"] == "running"
    assert pilot.queue.take() is None
    pilot.online.remove("mac")
    restarted = pilot.create(restart=True)
    report = restarted.run(charter)
    complete(pilot, report)
    assert [h for h, _ in pilot.calls] == ["mac", "linux", "linux", "linux"]
    assert len({c["call_id"] for c in report["costs"]["calls"]}) == 8
    with pytest.raises(PermissionError):
        restarted.apply(charter, report["receipt"], approve=lambda *_: False)
    assert not git(pilot.root, "status", "--porcelain")
    landed = restarted.apply(charter, report["receipt"], approve=lambda *_: True)
    assert landed["applied"] and not landed["deployed"]
    assert git(pilot.root, "write-tree").decode().strip() == report["outcomes"]["signup/main"]["tree"]
    with pytest.raises(PermissionError):
        pilot.create(restart=True).apply(charter, report["receipt"], approve=lambda *_: True)
    archive("restart.json", dict(report=report, applied=landed["applied"], calls=pilot.calls))


def test_ambiguity(pilot):
    pilot.requirements[2].update(actor="TBD", outcome="Who may cancel a subscription?")
    pilot.save(pilot.requirements)
    run = pilot.create()
    result = run.run(pilot.sign(run))
    assert result["state"] == "partial" and result["receipt"] is None
    assert set(result["decisions"]) == {"cancellation/main"}
    assert len(pilot.calls) == 3
    assert all(row["receipt"] for k,row in result["outcomes"].items() if k != "cancellation/main")
    archive("ambiguous.json", result)


@pytest.mark.parametrize("fault", ["budget","revoked","base","deadline","revision","freeze"])
def test_fence(pilot, fault):
    if fault == "budget":
        pilot.price = 3*USD
    run = pilot.create(budget=4*USD if fault == "budget" else 20*USD)
    charter = pilot.sign(run, apply=True)
    assert run.run(charter, steps=1)["state"] == "running"
    if fault == "revoked":
        pilot.authority = False
    elif fault == "deadline":
        pilot.now = charter["deadline"]
    elif fault == "revision":
        pilot.requirements[0]["outcome"] = "another specification"
        pilot.save(pilot.requirements)
    elif fault == "base":
        git(pilot.root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
            "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "--no-gpg-sign", "-m", "advance")
    elif fault == "freeze":
        run.freeze(charter, "hold")
    report = run.run(charter)
    assert not report.get("receipt") and len(pilot.calls) == 1
    assert run.budget.receipt()["reserved_microusd"] == 0
    with pytest.raises(PermissionError):
        run.apply(charter, "unapproved", approve=lambda *_: True)
    assert not git(pilot.root, "status", "--porcelain")
    archive(fault+".json", report)


def test_failed_combination(pilot):
    pilot.final["cases"][2]["expected"] = "wrong"
    run = pilot.create()
    result = run.run(pilot.sign(run))
    assert result["evidence"] and not result["receipt"] and result["state"] == "partial"
    assert any(c["assertion"]=="integration" and c["status"]=="failed" for c in result["checks"])
    with pytest.raises(ValueError):
        reproduce(pilot.root, result["evidence"])
    archive("failed-integration.json", result)


def test_no_dispatch_without_authority_and_capacity(pilot):
    run = pilot.create(enabled=False)
    with pytest.raises(PermissionError):
        run.run(pilot.sign(run))
    run = pilot.create()
    charter = pilot.sign(run)
    pilot.online.remove("verification")
    with pytest.raises(ValueError):
        run.run(charter)
    assert not pilot.calls and not pilot.queue.status()
    pilot.online.add("verification")
    charter["budget"] *= 2
    with pytest.raises(PermissionError):
        run.run(charter)
    assert not pilot.calls and not pilot.queue.status()


def test_restart_after_receipt_before_acknowledgement(pilot, monkeypatch):
    run = pilot.create()
    charter = pilot.sign(run)
    with monkeypatch.context() as m:
        def interrupt(*args, **kwargs):
            raise InterruptedError("coordinator stopped")
        m.setattr(pilot.queue, "_finish", interrupt)
        with pytest.raises(InterruptedError):
            run.run(charter)
    assert len(pilot.calls) == 1
    report = pilot.create(restart=True).run(charter)
    complete(pilot, report)
    archive("interrupted.json", report)


def test_separate_release_and_restore(pilot):
    from types import SimpleNamespace
    writes = []
    run = pilot.create()
    charter = pilot.sign(run, apply=True)
    receipt = run.run(charter)["receipt"]
    run.apply(charter, receipt, approve=lambda *_: True)
    target = SimpleNamespace(name="simulated", content_revision=lambda: "edited",
        protect=lambda revision: "protected", rehearse=lambda backup: True,
        publish=lambda tree, expected: writes.append("publish"), verify=lambda *_: False,
        restore=lambda *_: writes.append("restore") is None, verify_restored=lambda _: True)
    def release():
        return run.deploy(charter, receipt, target, expected_content="original", approve=lambda *_: True)
    with pytest.raises(ValueError, match="content"):
        release()
    assert not writes
    target.content_revision = lambda: "original"
    result = release()
    assert result["state"] == "restored" and writes == ["publish","restore"]
    with pytest.raises(PermissionError):
        release()
    archive("recovery.json", dict(writes=writes, state=result["state"]))


def test_candidate_isolation_and_late_revocation(pilot):
    run = pilot.create()
    charter = pilot.sign(run, apply=True)
    report = run.run(charter)
    ticket = str(report["outcomes"]["signup/main"]["ticket_id"])
    pilot.queue.enqueue([dict(ticket_id="outside", file_scope=["other.py"], depends_on=[ticket])])
    assert not pilot.queue.take("outside")
    def revoke(*args):
        pilot.authority = False
        return True
    with pytest.raises(PermissionError):
        run.apply(charter, report["receipt"], approve=revoke)
    assert not git(pilot.root, "status", "--porcelain")
    run.freeze(charter, "revoke")
    frozen = run.run(charter)
    assert frozen["state"] == "frozen" and frozen["evidence"] == report["receipt"]
    assert not frozen["receipt"]


def test_fully_settled_ceiling(pilot):
    run = pilot.create(budget=4*USD)
    charter = pilot.sign(run, apply=True)
    run.run(charter, steps=1)
    # A separate simulated verifier settles its approved charge before resume.
    run.budget.reserve("independent-review", 3*USD, reason="independent review", attempt="fixture-review")
    run.budget.settle("independent-review", 3*USD, actual="fixture-reviewer", status="ok")
    result = pilot.create(budget=4*USD, restart=True).run(charter)
    assert result["state"] == "partial" and result["decisions"]["stop"] == "budget exhausted"
    assert not result["receipt"] and len(pilot.calls) == 1
    assert result["costs"]["spent_microusd"] == result["costs"]["cap_microusd"]
    assert result["costs"]["reserved_microusd"] == 0
    with pytest.raises(PermissionError):
        run.apply(charter, "unapproved", approve=lambda *_: True)
    archive("ceiling.json", result)


def test_expired_ambiguous_charge_is_fenced(pilot, monkeypatch):
    run = pilot.create()
    charter = pilot.sign(run)
    with monkeypatch.context() as m:
        def lost(*args, **kwargs):
            raise InterruptedError("lost receipt acknowledgement")
        m.setattr(pilot.queue, "_finish", lost)
        with pytest.raises(InterruptedError):
            run.run(charter)
    pilot.now += pilot.queue.ttl + 1
    result = pilot.create(restart=True).run(charter)
    assert not result["receipt"]
    assert "expired" in result["decisions"]["signup/main"]
    assert len(pilot.calls) == 2
    assert result["costs"]["spent_microusd"] == 2*USD
    archive("expired.json", result)
