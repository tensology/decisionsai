"""Phase 3: real Git and SQLite, deterministic providers, no external writes."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import subprocess
import threading

import pytest

from distr.core.trust.relay_budget import BudgetExceeded, RelayBudget
from distr.core.workflow.durable_scheduler import DurableScheduler
from distr.core.workflow.execution_router import RelayRoute, select_relay_route
from distr.core.workflow.relay_adapters import local_ollama_route, whitespace_route
from distr.core.workflow.relay_engine import (
    AdaptivePolicy, RelayPlan, RelayShard, relay_approval, run_adaptive_relay,
)

USD = 1_000_000
LOCAL = "muse-glimmer:30b-mlx"
TRUST = {"autonomy_mode": "streamlined", "score": 99}


def git(root, *args, data=None):
    return subprocess.check_output(["git", "-C", str(root), *args], input=data)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    git(root, "init", "-b", "main")
    (root / "a.py").write_text("VALUE = 1   \n")
    git(root, "add", ".")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
        "-c", "core.hooksPath=/dev/null", "commit", "--no-gpg-sign", "-m", "fixture")
    (root / "private.txt").write_text("untracked")
    head = git(root, "rev-parse", "HEAD")
    before = git(root, "status", "--porcelain")
    yield root
    assert git(root, "status", "--porcelain") == before
    assert head == git(root, "rev-parse", "HEAD")
    assert (root / "private.txt").read_text() == "untracked"
    assert (root / "a.py").read_text() == "VALUE = 1   \n"
    assert git(root, "worktree", "list", "--porcelain").count(b"worktree ") == 1


def response(options, **extra):
    return {**dict(ok=True, actual_model=options["model"], destination=options["destination"],
                   cost_microusd=USD, output_tokens=5, edits={"a.py": "VALUE = 2\n"}), **extra}


def route(invoke, model=LOCAL, task="logic", destination="local"):
    return RelayRoute(model, destination, "local" if model == LOCAL else "hosted", task,
                      "rates-v1", 3 * USD, 256, invoke, USD)


def prepare(repo, *, paths=("a.py",), policy=None, graph=None, **fields):
    plan = RelayPlan("11", "9", "Implement the contract",
                     shards=[RelayShard(f"w{i}", "engineer", "implement", (path,), "logic")
                             for i, path in enumerate(paths)],
                     frozen_contracts="stable interface", acceptance_checks=["required regression"])
    for key, value in fields.items():
        setattr(plan, key, value)
    policy = policy or AdaptivePolicy("milestone", 20*USD, 5*USD, ("local",), (LOCAL,))
    scheduler = DurableScheduler(repo, repo.parent / "project.sqlite", graph=graph)
    scheduler.enqueue([dict(ticket_id="11", project_id=9, file_scope=list(paths),
                            **({"graph_refs": ["requirement:trim"]} if graph else {}),
                            interface_contract=plan.frozen_contracts, restrictions=["No deployment"],
                            acceptance_checks=["required regression"], relay_approval=relay_approval(plan, policy))])
    return dict(chat_id=5, scheduler=scheduler, token=scheduler.take(), plan=plan, policy=policy)


@pytest.mark.parametrize("fault", ["ambiguity", "overlap", "missing_checks", "destination", "expired",
                                    "tampered", "missing_bound", "dirty"])
def test_preflight_blocks_before_spend(repo, fault):
    paths = {"overlap": ("new", "new/inner"), "dirty": ("private.txt",)}.get(fault, ("a.py",))
    ctx = prepare(repo, paths=paths, needs_clarification=fault == "ambiguity",
                  acceptance_checks=[] if fault == "missing_checks" else ["required regression"])
    calls = []
    choice = route(lambda *a, **kw: calls.append(kw))
    if fault == "expired":
        ctx["scheduler"].cancel("11")
    if fault == "tampered":
        ctx["plan"].original_request = "different request"
    if fault == "destination":
        choice = replace(choice, destination="not-approved")
    if fault == "missing_bound":
        choice = replace(choice, max_microusd=None)
    report = run_adaptive_relay(**ctx, routes=[choice])
    assert not report["ok"] and not calls and "receipt" not in report


@pytest.mark.parametrize("fault", ["escape", "unexpected_model", "cancel", "failure", "too_long", "timeout"])
def test_failure_stays_isolated(repo, fault):
    ctx = prepare(repo)
    cancelled = threading.Event()
    def builder(payload, **options):
        assert payload["restrictions"] == ["No deployment"]
        assert options["max_output_tokens"] == 256
        if fault == "timeout":
            raise TimeoutError("missing provider settlement")
        if fault == "cancel":
            cancelled.set()
        changes = {"escape": {"edits": {"other.py": "wrong"}},
                   "unexpected_model": {"actual_model": "unexpected"},
                   "failure": {"ok": False, "error": "failed"}, "too_long": {"output_tokens": 257}}
        return response(options, **changes.get(fault, {}))
    report = run_adaptive_relay(**ctx, routes=[route(builder)], cancelled=cancelled)
    assert not report["ok"] and not report["landed"] and not report["verified"]
    assert report["receipt"]["reserved_microusd"] == (3*USD if fault == "timeout" else 0)
    if fault == "failure":
        assert report["receipt"]["spent_microusd"] == 2*USD
    if fault == "cancel":
        assert report["status"] == "cancelled"
    if fault == "unexpected_model":
        assert report["receipt"]["calls"][-1]["outcome"]["actual"] == "unexpected"


def test_atomic_cap_and_callback_replay(tmp_path):
    path = tmp_path / "budget.db"
    account = RelayBudget(path, "same", 20*USD)
    account.reserve("first", 13*USD)
    account.settle("first", 12*USD, actual="live")
    account.reserve("verification", 5*USD)
    barrier = threading.Barrier(2)
    def race(key):
        peer = RelayBudget(path, "same", 20*USD)
        barrier.wait(timeout=5)
        try:
            peer.reserve(key, 3*USD)
            return True
        except BudgetExceeded:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(race, ["second", "third"])) == 1
    assert account.receipt()["available_microusd"] == 0
    assert not account.settle("first", 12*USD, actual="live")
    with pytest.raises(ValueError):
        account.settle("first", USD, actual="live")
    assert account.receipt()["spent_microusd"] == 12*USD


def test_local_repair_escalation_and_reconstruction(repo, tmp_path):
    policy = AdaptivePolicy("milestone", 20*USD, 5*USD, ("local", "approved"), (LOCAL,), ("expert",))
    ctx = prepare(repo, policy=policy)
    def invoke(payload, **options):
        if options["model"] == LOCAL:
            return response(options, ok=False, error="repair needed", edits={})
        assert payload["previous_failure"] == "repair needed"
        return response(options)
    result = run_adaptive_relay(**ctx, routes=[route(invoke), route(invoke, "expert", destination="approved")],
                                trust_profile=TRUST)
    assert result["status"] == "staged" and not result["verified"] and not result["landed"], result
    calls = result["receipt"]["calls"][1:]
    assert [r["outcome"]["actual"] for r in calls] == [LOCAL, LOCAL, "expert"]
    assert [r["quote"]["reason"] for r in calls] == ["primary", "repair", "approved escalation"]
    assert result["receipt"]["spent_microusd"] == 3*USD
    assert result["receipt"]["reserved_microusd"] == 5*USD
    account = RelayBudget(ctx["scheduler"].db_path, policy.account, policy.cap_microusd)
    manifest, patch = account.candidate(ctx["token"]["attempt"])
    assert manifest == result["candidate"]
    assert manifest["verification"] == "pending" and manifest["refinement_passes"] == 0
    assert manifest["acceptance_checks"] == ["required regression"]
    target = tmp_path / "restore"
    git(repo, "worktree", "add", "--detach", str(target), manifest["base"])
    try:
        git(target, "apply", "--index", "-", data=patch)
        assert (target / "a.py").read_text() == "VALUE = 2\n"
        assert git(target, "write-tree").decode().strip() == manifest["tree"]
    finally:
        git(repo, "worktree", "remove", "-f", str(target))


def test_sensitive_form_and_parallel_shards(repo):
    policy = AdaptivePolicy("milestone", 20*USD, 5*USD, ("local",), (LOCAL,), refinement_models=(LOCAL,))
    ctx = prepare(repo, paths=("a.py", "billing/form.html"), policy=policy)
    def build(payload, **options):
        path = payload["shard"]["owned_paths"][0]
        return response(options, edits={path: "built\n"})
    def refine(payload, **options):
        assert set(payload["policy"]["reviews"]) == {"security", "visual"}
        if payload["files"]["billing/form.html"] == "built\n":
            return response(options, material_findings=1, edits={"billing/form.html": "refined\n"})
        return response(options, material_findings=0, edits={})
    result = run_adaptive_relay(**ctx, routes=[route(build), route(refine, task="refinement")])
    assert result["status"] == "staged", result
    manifest = result["candidate"]
    assert manifest["refinement_passes"] == 2 and manifest["required_reviews"] == ["security", "visual"]
    budget = RelayBudget(ctx["scheduler"].db_path, policy.account, policy.cap_microusd)
    assert b"+refined" in budget.candidate(manifest["attempt"])[1]


def test_task_cost_includes_repairs_and_known_tools_win():
    cheap = replace(route(print), repair_microusd=2*USD)
    steady = replace(route(print, "steady"), expected_microusd=2*USD)
    assert select_relay_route([cheap, steady], "logic", ("local",),
                              allowed_models=[LOCAL, "steady"]) == steady
    tool = whitespace_route()
    other = replace(cheap, task=tool.task)
    assert select_relay_route([other, tool], tool.task, ("local", "local-tool"),
                              allowed_models=[LOCAL, tool.model]) == tool
    assert local_ollama_route("glimmer", "logic").model == LOCAL
    with pytest.raises(ValueError):
        local_ollama_route("foo:cloud", "logic")


def test_deterministic_stage(repo):
    policy = AdaptivePolicy("tools", 5*USD, 5*USD, ("local-tool",), ("trim-whitespace",))
    shard = RelayShard("trim", "engineer", "trim", ("a.py",), operation="trim-whitespace")
    ctx = prepare(repo, policy=policy, shards=[shard])
    result = run_adaptive_relay(**ctx, routes=[whitespace_route()])
    assert result["status"] == "staged", result
    assert result["receipt"]["spent_microusd"] == 0
    assert result["receipt"]["reserved_microusd"] == 5*USD


def test_settled_repair_cost_changes_selection(repo):
    policy = AdaptivePolicy("history", 20*USD, 5*USD, ("local",), (LOCAL, "other"))
    ctx = prepare(repo, policy=policy)
    budget = RelayBudget(ctx["scheduler"].db_path, policy.account, policy.cap_microusd)
    for i, reason in enumerate(("primary", "repair")):
        key = f"earlier:builder:w0:{i}"
        budget.reserve(key, 3*USD, attempt="earlier", reason=reason, task="logic",
                       rate_version="rates-v1", destination="local", selected=LOCAL)
        budget.settle(key, USD, actual=LOCAL, status="ok" if i else "failed")
    other = replace(route(lambda p, **kw: response(kw), "other"), expected_microusd=1_250_000)
    result = run_adaptive_relay(**ctx, routes=[route(lambda p, **kw: response(kw)), other])
    assert result["status"] == "staged", result
    assert result["receipt"]["calls"][-1]["outcome"]["actual"] == "other"


def test_refinement_disconnect_holds_only_unconfirmed_charge(repo):
    policy = AdaptivePolicy("reviews", 20*USD, 5*USD, ("local",), (LOCAL,), refinement_models=(LOCAL,))
    ctx = prepare(repo, policy=policy, is_sensitive=True)

    def disconnect(*args, **kwargs):
        raise RuntimeError("interrupted")

    result = run_adaptive_relay(**ctx, routes=[route(lambda p, **kw: response(kw)),
                                              route(disconnect, task="refinement")])
    assert result["status"] == "blocked" and "unconfirmed" in result["reason"]
    assert result["receipt"]["reserved_microusd"] == 3*USD
    assert not ctx["scheduler"].validate_attempt(ctx["token"])


def test_verification_reserve_prevents_builder_dispatch(repo):
    policy = AdaptivePolicy("limited", 7*USD, 5*USD, ("local",), (LOCAL,))
    calls = []
    result = run_adaptive_relay(**prepare(repo, policy=policy), routes=[route(lambda p, **kw: calls.append(kw))])
    assert not calls and result["status"] == "blocked"
    assert result["receipt"]["available_microusd"] == 7*USD


def test_actual_untracked_write_in_worker_rejected(repo):
    from pathlib import Path

    def rogue(payload, **options):
        locations = git(repo, "worktree", "list", "--porcelain").decode().splitlines()
        worker, = [Path(line[9:]) for line in locations if line.startswith("worktree ") and line.endswith("/worker")]
        (worker / "unowned.txt").write_text("unexpected")
        return response(options)

    result = run_adaptive_relay(**prepare(repo), routes=[route(rogue)])
    assert result["status"] == "blocked" and "unexpected worktree write" in result["reason"], result
    assert not (repo / "unowned.txt").exists()


@pytest.mark.parametrize("include_check", [True, False])
def test_graph_checks_bind_candidate(repo, include_check):
    from distr.core.codegraph.project_graph import ProjectGraph
    from distr.core.codegraph.store import GraphStore

    spec = dict(project="9", nodes=[dict(key="requirement:trim", source="approved:trim"),
                                  dict(key="test:trim", check="formatting", source="tests/format.py:1")],
                edges=[dict(src="test:trim", kind="verifies", dst="requirement:trim", source="approved:trim")])
    with GraphStore(repo.parent / "graph.sqlite") as store:
        graph = ProjectGraph(repo, 9, store, loader=lambda _: spec)
        graph.refresh()
        checks = ["required regression"] + (["formatting"] if include_check else [])
        ctx = prepare(repo, graph=graph, acceptance_checks=checks)
        calls = []

        def build(payload, **options):
            calls.append(payload)
            return response(options)

        report = run_adaptive_relay(**ctx, routes=[route(build)])
        if include_check:
            assert report["status"] == "staged", report
            assert calls[0]["impact_revision"] == report["candidate"]["impact_revision"] == ctx["token"]["impact"]["revision"]
            assert "formatting" in report["candidate"]["acceptance_checks"]
        else:
            assert not calls and report["reason"] == "missing acceptance checks"


@pytest.mark.parametrize("findings,expected", [(0, 1), (1, 2)])
def test_refinement_stops_at_zero_or_two(repo, findings, expected):
    policy = AdaptivePolicy("reviews", 20*USD, 5*USD, ("local",), (LOCAL,), refinement_models=(LOCAL,))
    ctx = prepare(repo, policy=policy, is_sensitive=True)
    calls = []

    def review(payload, **options):
        calls.append(payload)
        edits = {"a.py": f"VALUE = {len(calls)+2}\n"} if findings else {}
        return response(options, material_findings=findings, edits=edits)

    result = run_adaptive_relay(**ctx, routes=[route(lambda p, **kw: response(kw)),
                                              route(review, task="refinement")])
    assert result["status"] == "staged", result
    assert result["candidate"]["refinement_passes"] == len(calls) == expected
    assert result["candidate"]["required_reviews"] == ["security"]
