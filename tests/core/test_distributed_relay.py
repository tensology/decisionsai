"""Durable worker fencing. Set RELAY_PILOT_HOST to linux or linux-vm for the live pilot."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading

import pytest

from distr.core.trust.relay_budget import RelayBudget
from tests.core.test_independent_relay import queue as git_queue
from distr.core.workflow.distributed import DistributedRelay, WorkerClient, sha
from distr.core.workflow.durable_scheduler import DurableScheduler
from distr.core.workflow.swarm_runtime import run_distributed_wave


@pytest.fixture
def queue(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    clock = [1000]
    scheduler = DurableScheduler(root, tmp_path / "jobs.db", clock=lambda: clock[0])
    scheduler.enqueue([dict(ticket_id="5", project_id=9, file_scope=["input.txt"],
                            worker_hosts=["mac", "linux", "linux-vm"])])
    token = scheduler.take()
    relay = DistributedRelay(scheduler, token, machines=["mac", "linux", "linux-vm"], enabled=True)
    relay.clock = clock
    return relay


def task(name="format", **kw):
    return dict(dict(shard=name, hosts=["mac", "linux"], operation="trim-whitespace",
                     text="one   \r\ntwo\t\n", model="builtin", version="v1"), **kw)


def register(relay, host, **kw):
    client = WorkerClient(host)
    profile = dict(request="pull", env=("darwin" if host == "mac" else "linux") + "-arm64",
                   runtime="node-test", models={"builtin": "v1"}, loaded=["builtin"],
                   memory=2048, slots=3, queue=0)
    relay.register(client, {**profile, **kw})
    return client


def result(g, text="one\r\ntwo\n"):
    return dict(g, output=text, digest=sha(text))


def test_defaults_and_restrictions(queue):
    with pytest.raises(ValueError, match="disabled"):
        DistributedRelay(queue.scheduler, queue.token).execute(task())
    with pytest.raises(ValueError, match="unregistered"):
        WorkerClient("other")
    with pytest.raises(PermissionError):
        DistributedRelay(queue.scheduler, queue.token, enabled=True).register(WorkerClient("linux"), {})
    register(queue, "linux")
    with pytest.raises(ValueError, match="unavailable"):
        queue.grant(task(hosts=["mac"]))
    with pytest.raises(ValueError, match="operation"):
        queue.grant(task(operation="shell"))
    with pytest.raises(ValueError, match="incompatible"):
        queue.grant(task(environments=["darwin-arm64"]))
    with pytest.raises(ValueError, match="incompatible"):
        register(queue, "linux", env="darwin-arm64")
    assert not queue.history()


def test_profiles_load_and_reserved_capacity(queue):
    register(queue, "mac", slots=1)
    with pytest.raises(ValueError, match="capacity"):
        queue.grant(task(hosts=["mac"]))
    register(queue, "linux", memory=4)
    with pytest.raises(ValueError, match="capacity"):
        queue.grant(task())
    queue.clock[0] += 61
    with pytest.raises(ValueError, match="hardware unavailable"):
        queue.grant(task())
    register(queue, "mac", models={"small": "v2"}, loaded=[])
    remote = register(queue, "linux", models={"small": "v2"}, loaded=["small"])
    job = task(model="small", version="v2", operation="local-inference")
    assert queue.grant(job)[0] is remote


def test_drain_and_rollback(queue):
    remote = register(queue, "linux")
    local = register(queue, "mac")
    queue.drain("linux")
    assert queue.grant(task())[0] is local
    queue.drain("linux", False)
    job = task("second")
    _, old = queue.grant(job)
    queue.remote_enabled(False)
    with pytest.raises(ValueError):
        queue.accept(remote, job, result(old))
    mac = register(queue, "mac")
    assert queue.grant(job)[0] is mac
    assert queue.history()[1]["status"] == "revoked"


def test_charge_fence_and_input_minimisation(queue):
    budget = RelayBudget(queue.scheduler.db_path, "milestone", 20)
    budget.reserve("unknown", 3, attempt=queue.token["attempt"], reason="provider")
    register(queue, "linux")
    job = task(credentials="never sent", other_project="private")
    with pytest.raises(ValueError, match="reconcile"):
        queue.grant(job)
    budget.settle("unknown", 1)
    _, grant = queue.grant(job)
    assert json.loads(grant["input"]) == {"text": job["text"]}
    assert "private" not in json.dumps(grant) and "never sent" not in json.dumps(grant)


@pytest.mark.parametrize("fault", ["digest", "env", "model", "attempt", "generation", "destination",
                                    "input_digest", "version", "runtime", "incorrect_output", "impostor"])
def test_corrupt_or_obsolete(queue, fault):
    worker = register(queue, "linux")
    _, grant = queue.grant(task())
    reply = result(grant)
    if fault == "incorrect_output":
        reply = result(grant, "wrong")
    elif fault == "impostor":
        worker = WorkerClient("linux")
    else:
        reply[fault] = "wrong"
    with pytest.raises(ValueError):
        queue.accept(worker, task(), reply)
    assert queue.history()[0]["artifact_digest"] is None


def test_timeout_restart_and_parent_fence(queue):
    remote = register(queue, "linux")
    _, old = queue.grant(task())
    queue.clock[0] += 31
    mac = register(queue, "mac")
    _, grant = queue.grant(task())
    assert grant["generation"] == 2
    with pytest.raises(ValueError):
        queue.accept(remote, task(), result(old))
    artifact = queue.accept(mac, task(), result(grant))
    with pytest.raises(ValueError):
        queue.accept(mac, task(), result(grant))
    fresh = DistributedRelay(queue.scheduler, queue.token, enabled=True)
    assert fresh.grant(task()) == (None, artifact)
    queue.scheduler.cancel("5")
    with pytest.raises(ValueError, match="stale"):
        fresh.grant(task())


@contextmanager
def live(relay, host):
    client = WorkerClient(host)
    try:
        relay.register(client, client.start())
        yield client
    finally:
        relay.disconnect(client)
        client.close()
        assert client.proc.poll() is not None


def test_real_cancellation_and_cleanup(queue):
    with live(queue, "mac") as client:
        _, grant = queue.grant(task())
        client.send(grant)
        stop = threading.Event()
        stop.set()
        with pytest.raises(InterruptedError):
            client.read(3, stop)
    assert queue.history()[0]["status"] == "disconnected"


def test_phase3_to_phase4(git_queue):
    from tests.core.test_independent_relay import case
    from distr.core.trust.independent import prepare_verification, VerificationGate
    from distr.core.workflow.relay_engine import (
        AdaptivePolicy, RelayPlan, RelayShard, relay_approval, run_adaptive_relay,
    )

    scheduler = git_queue
    host = os.environ.get("RELAY_PILOT_HOST", "mac")
    plan = RelayPlan("77", "9", "Trim whitespace", [
        RelayShard("editor", "engineer", "trim", ("app.py",), operation="trim-whitespace")],
        "preserve code", ["behaviour", "regression"])
    policy = AdaptivePolicy("format", 10, 3, ("private-workers",), ("trim-whitespace",))
    policy = prepare_verification(scheduler, plan, policy, lambda _: dict(version="1", cases=[
        case("behaviour", "print(open('app.py').read().splitlines()[0])", "VALUE = 1"),
        case("regression", "import app; print(app.VALUE)", "1")]))
    from tests.core.test_adaptive_relay import git
    (scheduler.root / "app.py").write_text("VALUE = 1   \n")
    git(scheduler.root, "add", "app.py")
    git(scheduler.root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
        "-c", "core.hooksPath=/dev/null", "commit", "--no-gpg-sign", "-m", "input")
    scheduler.enqueue([dict(ticket_id="77", project_id=9, file_scope=["app.py"], worker_hosts=[host],
                            relay_approval=relay_approval(plan, policy), interface_contract="preserve code",
                            acceptance_checks=plan.acceptance_checks)])
    token = scheduler.take()
    relay = DistributedRelay(scheduler, token, machines=[host], enabled=True)
    staged = run_adaptive_relay(chat_id=9, scheduler=scheduler, token=token, plan=plan,
                                policy=policy, routes=[relay.trim_route()])
    assert staged["status"] == "staged", staged
    gate = VerificationGate(scheduler, policy, lambda: dict(policy="1", checks="1", dependencies="1"), enabled=True)
    assert gate.verify(token)["verified"]
    assert not git(scheduler.root, "status", "--porcelain")
    assert relay.history()[0]["machine"] == host


def test_milestone_and_link_loss(queue):
    remote = os.environ.get("RELAY_PILOT_HOST", "mac")
    assert remote in ("mac", "linux", "linux-vm")
    jobs = [task("format-mac", hosts=["mac"]), task("test-peer", hosts=[remote],
            operation="json-test", text='{"ready":true}', field="ready")]
    wave = run_distributed_wave(5, queue, jobs)
    assert wave["all_passed"], wave
    combined = [r["artifact"]["output"] for r in wave["results"]]
    assert combined == ["one\r\ntwo\n", "true"]
    assert [r["artifact"]["machine"] for r in wave["results"]] == ["mac", remote]
    revision = sha(json.dumps(combined))
    recovery = task("recover", hosts=sorted({"mac", remote}))
    with live(queue, remote) as lost:
        worker, first = queue.grant(recovery)
        worker.send(first)
        # Lose the channel before accepting any response. Retain the delayed frame for replay.
        queue.disconnect(lost)
        delayed = worker.read(5)
    with live(queue, "mac") as replacement:
        _, next_grant = queue.grant(recovery)
        replacement.send(next_grant)
        accepted = queue.accept(replacement, recovery, replacement.read(5))
        replacement.send({"ack": next_grant["attempt"]})
    assert accepted["generation"] == 2 and accepted["machine"] == "mac"
    with live(queue, remote) as reconnected:
        with pytest.raises(ValueError, match="obsolete"):
            queue.accept(reconnected, recovery, delayed)
    assert all(queue.grant(job)[0] is None for job in jobs)
    history = queue.history()
    assert len(history) == 4
    assert [r["status"] for r in history[-2:]] == ["disconnected", "completed"]
    assert all(r["artifact_digest"] for r in history[:2])
    with live(queue, remote) as cancelled:
        _, pending = queue.grant(task("cancel", hosts=[remote]))
        cancelled.send(pending)
        queue.scheduler.cancel("5")
        with pytest.raises(ValueError, match="stale"):
            queue.accept(cancelled, task("cancel", hosts=[remote]), cancelled.read(5))
    if os.getenv("RELAY_PILOT_EVIDENCE"):
        Path(os.environ["RELAY_PILOT_EVIDENCE"]).write_text(json.dumps(dict(
            pilot=remote, attempts=queue.history(), combined=combined, combined_digest=revision,
            inputs=jobs, local_reproduction=True, stale_rejected=True, cancelled_process_exited=True,
            completed_restarts=0), indent=2) + "\n")


@pytest.mark.parametrize("payload", [
    {"text": "password = 'fixture'"},
    {"owned_paths": [".env"]},
    {"text": "-----BEGIN " + "PRIVATE KEY-----"},
])
def test_restricted_data_denied_before_pull(queue, payload):
    with pytest.raises(ValueError, match="sensitive"):
        queue.execute(task(**payload))
    assert not queue.history()


def test_compatible_mac_fallback_and_explicit_blocker(queue, monkeypatch):
    start = WorkerClient.start
    def offline(self):
        if self.machine == "linux":
            raise ConnectionError("offline")
        return start(self)
    monkeypatch.setattr(WorkerClient, "start", offline)
    assert queue.execute(task())["machine"] == "mac"
    with pytest.raises(ValueError, match="incompatible environment"):
        queue.execute(task("linux-only", environments=["linux-x64"]))
    with pytest.raises(ValueError, match="hardware unavailable"):
        queue.execute(task("restricted", hosts=["linux"]))


def test_prefer_shorter_queue_and_reuse_checkpoint_without_connections(queue, monkeypatch):
    register(queue, "linux", queue=10)
    local = register(queue, "mac", queue=1)
    selected, grant = queue.grant(task())
    assert selected is local
    artifact = queue.accept(local, task(), result(grant))
    monkeypatch.setattr(WorkerClient, "start", lambda _: pytest.fail("completed work restarted"))
    assert queue.execute(task()) == artifact


def test_lease_restart_only_reuses_unchanged_revision(queue):
    local = register(queue, "mac")
    _, grant = queue.grant(task())
    artifact = queue.accept(local, task(), result(grant))
    queue.scheduler.pause(fence=True)
    queue.scheduler.resume()
    fresh = DistributedRelay(queue.scheduler, queue.scheduler.take(), enabled=True)
    assert fresh.execute(task()) == artifact
    changed = fresh.execute(task(text="edited   \n"))
    assert changed["output"] == "edited\n" and changed["generation"] == 2


def test_simultaneous_pulls_admit_one_attempt(queue):
    from concurrent.futures import ThreadPoolExecutor
    register(queue, "mac")
    register(queue, "linux")
    barrier = threading.Barrier(2)
    def attempt():
        barrier.wait(3)
        try:
            return queue.grant(task())[1]["attempt"]
        except ValueError as exc:
            assert "already running" in str(exc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        assert sum(bool(f.result()) for f in futures) == 1
    assert len(queue.history()) == 1


def test_threaded_graph_fence(tmp_path):
    from distr.core.codegraph.project_graph import ProjectGraph
    from distr.core.codegraph.store import GraphStore

    root = tmp_path / "graph-project"
    root.mkdir()
    (root / "app.py").write_text("def work(): return True\n")
    spec = dict(project="9", nodes=[dict(key="requirement:work", source="approved:work"),
                                  dict(key="test:work", check="behaviour", source="tests/work.py:1")],
                edges=[dict(src="test:work", kind="verifies", dst="requirement:work", source="approved:work")])
    with GraphStore(tmp_path / "facts.db") as store:
        graph = ProjectGraph(root, 9, store, loader=lambda _: spec)
        graph.refresh()
        scheduler = DurableScheduler(root, tmp_path / "jobs.db", graph=graph)
        scheduler.enqueue([dict(ticket_id="35", project_id=9, file_scope=["app.py"],
                                graph_refs=["requirement:work"])])
        relay = DistributedRelay(scheduler, scheduler.take(), enabled=True)
        wave = run_distributed_wave(5, relay, [task()])
        assert wave["all_passed"], wave
        spec["nodes"][1]["check"] = "new contract"
        assert not run_distributed_wave(5, relay, [task()])["all_passed"]
