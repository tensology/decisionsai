"""M5 Fleet Orchestration tests: leases, graph partition waves, merge queue, auto-revert, records."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_FLEET_LEASES", str(tmp_path / "trust" / "fleet_leases.json"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy_state.json"))
    monkeypatch.setenv("DECISIONS_CODEGRAPH_DB", str(tmp_path / "graph.sqlite"))
    return tmp_path


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60, check=True)
    return (proc.stdout or "").strip()


_UNIQUE_NAMES = ("zebracore", "quasarbeam", "lumenflux", "orbitdrift", "cobaltwave", "prismfield")


def _fleet_repo(tmp_path: Path, modules: int = 10, *, marker: bool = False, unique_symbols: bool = False) -> Path:
    repo = tmp_path / "fleet-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=str(repo), check=True)
    _git(repo, "config", "user.email", "fleet@example.test")
    _git(repo, "config", "user.name", "Fleet")
    for index in range(1, modules + 1):
        name = _UNIQUE_NAMES[index - 1] if unique_symbols and index <= len(_UNIQUE_NAMES) else f"slice_{index}_worker"
        (repo / f"module_{index}.py").write_text(
            f"def {name}():\n    return {index}\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    if marker:
        (repo / ".decisions").mkdir()
        (repo / ".decisions" / "graph.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


# ------------------------------------------------------------------ leases


def test_leases_acquire_conflict_expire_release(tmp_path):
    from distr.core.fleet.leases import LeaseStore

    store = LeaseStore(tmp_path / "leases.json")
    first = store.acquire("agent-1", ["module_1.py"], ttl_seconds=600, card_id="card-1")
    assert first["ok"] is True and first["granted"] == ["file:module_1.py"]
    conflict = store.acquire("agent-2", ["module_1.py"], ttl_seconds=600, card_id="card-2")
    assert conflict["ok"] is False
    assert conflict["conflicts"][0]["held_by"] == "agent-1"
    assert conflict["granted"] == []
    # all-or-nothing: a partially-overlapping request grants nothing
    partial = store.acquire("agent-2", ["module_2.py", "module_1.py"])
    assert partial["ok"] is False and store.active().get("file:module_2.py") is None
    # disjoint works
    assert store.acquire("agent-2", ["module_2.py"])["ok"] is True
    # same agent can re-acquire (renew) its own lease
    assert store.acquire("agent-1", ["module_1.py"], ttl_seconds=900)["ok"] is True

    # expiry: force the lease timestamp into the past → swept, other agent can acquire
    data = json.loads((tmp_path / "leases.json").read_text(encoding="utf-8"))
    for key in ("file:module_1.py",):
        data["leases"][key]["expires_ts"] = 0.0
    (tmp_path / "leases.json").write_text(json.dumps(data), encoding="utf-8")
    assert "file:module_1.py" not in store.active()
    assert store.acquire("agent-2", ["module_1.py"])["ok"] is True

    released = store.release("agent-2")
    assert "file:module_2.py" in released["released"]
    assert "file:module_1.py" in released["released"]
    assert store.active() == {}


# ------------------------------------------------------------------ partition


def test_partition_disjoint_waves_agent_cap_and_conflicts(tmp_path):
    from distr.core.fleet.partition import partition_cards

    cards = [{"card_id": f"c{i}", "agent_id": f"a{i}", "files": [f"module_{i}.py"]} for i in range(1, 11)]
    plan = partition_cards(tmp_path, cards, agents=10)
    assert plan["waves_count"] == 1 and plan["max_concurrent"] == 10
    assert plan["conflicts"] == [] and plan["wave_entries"][0] == [f"c{i}" for i in range(1, 11)]

    capped = partition_cards(tmp_path, cards, agents=4)
    assert capped["waves_count"] == 3
    assert [len(w) for w in capped["wave_entries"]] == [4, 4, 2]
    assert capped["max_concurrent"] == 4

    overlapping = [
        {"card_id": "a", "files": ["module_1.py"]},
        {"card_id": "b", "files": ["module_1.py"]},
        {"card_id": "c", "files": ["module_2.py"]},
    ]
    plan2 = partition_cards(tmp_path, overlapping, agents=10)
    assert plan2["waves_count"] == 2 and plan2["max_concurrent"] == 2
    conflict_pairs = {(c["a"], c["b"]) for c in plan2["conflicts"]}
    assert conflict_pairs == {("a", "b")}
    wave_of = {c: i for i, w in enumerate(plan2["wave_entries"]) for c in w}
    assert wave_of["a"] != wave_of["b"] and wave_of["c"] == wave_of["a"]


def test_partition_infers_footprints_from_code_graph(tmp_path):
    from distr.core.codegraph.indexer import index_workspace
    from distr.core.fleet.partition import partition_cards

    repo = _fleet_repo(tmp_path, modules=4, marker=True, unique_symbols=True)
    index_workspace(repo, full=True)
    cards = [
        {"card_id": "one", "title": "cleanup zebracore", "description": "cleanup zebracore function"},
        {"card_id": "two", "title": "cleanup lumenflux", "description": "cleanup lumenflux function"},
    ]
    plan = partition_cards(repo, cards, agents=5)
    assert plan["cards"][0]["footprint_source"] == "graph"
    files_one = set(plan["cards"][0]["files"])
    files_two = set(plan["cards"][1]["files"])
    assert "module_1.py" in files_one and "module_3.py" in files_two
    assert not (files_one & files_two)
    assert plan["waves_count"] == 1


# ------------------------------------------------------------------ merge queue + auto-revert


def test_merge_queue_merges_verifies_and_auto_reverts_post_merge_failure(tmp_path):
    from distr.core.fleet.merge_queue import MergeQueue
    from distr.core.fleet.orchestrator import make_agent_branch

    repo = _fleet_repo(tmp_path, modules=2)
    ok_branch = make_agent_branch(repo, "agent-1", "card-ok",
                                  {"module_1.py": "def slice_1_worker():\n    return 101\n"})
    break_branch = make_agent_branch(repo, "agent-2", "card-break",
                                     {"tests/test_break.py": "def test_break():\n    assert 1 == 2\n"})
    base_head = _git(repo, "rev-parse", "main")
    queue = MergeQueue(repo, test_command=[sys.executable, "-c", "import sys; sys.exit(0)"],
                       post_merge_test_command=[sys.executable, "-m", "pytest", "-q"])
    results = queue.process([
        {"card_id": "card-ok", "agent_id": "agent-1", "branch": ok_branch["branch"]},
        {"card_id": "card-break", "agent_id": "agent-2", "branch": break_branch["branch"]},
    ])
    ok = next(r for r in results if r["card_id"] == "card-ok")
    broke = next(r for r in results if r["card_id"] == "card-break")
    assert ok["status"] == "merged" and ok["merged"] is True and ok["commits"]
    assert broke["status"] == "auto_reverted" and broke["auto_reverted"] is True
    assert broke["revert_commit"]
    assert not (repo / "tests" / "test_break.py").exists(), "failing slice must be reverted off main"
    assert "return 101" in (repo / "module_1.py").read_text(encoding="utf-8")
    assert _git(repo, "rev-parse", "main") != base_head
    # main is healthy again
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=str(repo), capture_output=True, text=True)
    assert proc.returncode == 0


def test_merge_queue_conflict_reports_files_and_defers(tmp_path):
    from distr.core.fleet.merge_queue import MergeQueue
    from distr.core.fleet.orchestrator import make_agent_branch

    repo = _fleet_repo(tmp_path, modules=2)
    a = make_agent_branch(repo, "a", "card-a", {"module_1.py": "def slice_1_worker():\n    return 'A'\n"})
    b = make_agent_branch(repo, "b", "card-b", {"module_1.py": "def slice_1_worker():\n    return 'B'\n"})
    queue = MergeQueue(repo, test_command=[sys.executable, "-c", "import sys; sys.exit(0)"])
    results = queue.process([
        {"card_id": "card-a", "agent_id": "a", "branch": a["branch"]},
        {"card_id": "card-b", "agent_id": "b", "branch": b["branch"]},
    ])
    merged = [r for r in results if r["status"] == "merged"]
    conflicts = [r for r in results if r["status"] == "conflict"]
    assert len(merged) == 1 and len(conflicts) >= 1
    assert "module_1.py" in conflicts[0]["conflict_files"]
    assert "return 'A'" in (repo / "module_1.py").read_text(encoding="utf-8")


def test_merge_queue_pre_merge_test_failure_never_merges(tmp_path):
    from distr.core.fleet.merge_queue import MergeQueue
    from distr.core.fleet.orchestrator import make_agent_branch

    repo = _fleet_repo(tmp_path, modules=1)
    branch = make_agent_branch(repo, "a", "card-bad", {"tests/test_break.py": "def test_break():\n    assert 1 == 2\n"})
    head = _git(repo, "rev-parse", "main")
    queue = MergeQueue(repo, test_command=[sys.executable, "-m", "pytest", "-q"])
    results = queue.process([{"card_id": "card-bad", "agent_id": "a", "branch": branch["branch"]}])
    assert results[0]["status"] == "tests_failed" and results[0]["merged"] is False
    assert _git(repo, "rev-parse", "main") == head
    assert not (repo / "tests" / "test_break.py").exists()


# ------------------------------------------------------------------ orchestrator


def test_run_fleet_ten_cards_one_wave_records_tracks_receipt_and_revert(tmp_path):
    from distr.core.fleet import fleet_status, make_agent_branch, run_fleet
    from distr.core.trust.receipts import load_receipts
    from distr.core.workflow.revert import list_tracks, revert_card

    repo = _fleet_repo(tmp_path, modules=10)
    cards = []
    for index in range(1, 11):
        branch = make_agent_branch(
            repo, f"agent-{index}", f"card-{index}",
            {f"module_{index}.py": f"def slice_{index}_worker():\n    return {index * 10}\n"})
        cards.append({"card_id": f"card-{index}", "agent_id": f"agent-{index}",
                      "title": f"slice {index}", "files": [f"module_{index}.py"],
                      "branch": branch["branch"]})
    dry = run_fleet(repo, cards, agents=10, dry_run=True)
    assert dry["dry_run"] is True and len(dry["prepared"]) == 10 and dry["would_merge"] == 10
    assert not (tmp_path / "trust" / "fleet_runs.jsonl").exists()
    assert list_tracks(repo) == []

    record = run_fleet(repo, cards, agents=10, test_command=[sys.executable, "-c", "import sys; sys.exit(0)"])
    assert record["merged"] == 10 and record["prepared"] == 10
    assert record["waves"] == 1 and record["max_concurrent_agents"] == 10
    assert record["throughput_factor"] == 10.0
    assert record["conflicts"] == 0 and record["conflict_rate"] == 0.0
    assert record["auto_reverted"] == 0 and record["other_failed"] == 0
    assert len(record["tracks"]) == 10 and record["receipt_id"]
    for index in range(1, 11):
        assert f"return {index * 10}" in (repo / f"module_{index}.py").read_text(encoding="utf-8")
    runs_file = tmp_path / "trust" / "fleet_runs.jsonl"
    assert runs_file.is_file() and len(runs_file.read_text(encoding="utf-8").splitlines()) == 1
    assert fleet_status()["runs"] == 1 and fleet_status()["latest"]["merged"] == 10
    events = [r["event"] for r in load_receipts()]
    assert "fleet_run" in events
    tracks = list_tracks(repo)
    assert len(tracks) == 10 and all(t["status"] == "active" for t in tracks)

    # revert-by-track integration: undo one fleet card only
    result = revert_card(repo, "card-3", strategy="safe", test_command=[sys.executable, "-c", "pass"])
    assert result["ok"] is True
    assert "return 3" in (repo / "module_3.py").read_text(encoding="utf-8")
    assert "return 40" in (repo / "module_4.py").read_text(encoding="utf-8")


def test_run_fleet_seeded_post_merge_failure_auto_reverts_and_waves_split_conflicts(tmp_path):
    from distr.core.fleet import make_agent_branch, run_fleet

    repo = _fleet_repo(tmp_path, modules=3)
    ok1 = make_agent_branch(repo, "a1", "ok-1", {"module_1.py": "def slice_1_worker():\n    return 11\n"})
    breaker = make_agent_branch(repo, "a2", "breaker",
                                {"tests/test_break.py": "def test_break():\n    assert 1 == 2\n"})
    ok2 = make_agent_branch(repo, "a3", "ok-2", {"module_2.py": "def slice_2_worker():\n    return 22\n"})
    cards = [
        {"card_id": "ok-1", "agent_id": "a1", "branch": ok1["branch"], "files": ["module_1.py"]},
        {"card_id": "breaker", "agent_id": "a2", "branch": breaker["branch"], "files": ["tests/test_break.py"]},
        {"card_id": "ok-2", "agent_id": "a3", "branch": ok2["branch"], "files": ["module_2.py"]},
    ]
    record = run_fleet(repo, cards, agents=3,
                       test_command=[sys.executable, "-c", "import sys; sys.exit(0)"],
                       post_merge_test_command=[sys.executable, "-m", "pytest", "-q"])
    statuses = {r["card_id"]: r["status"] for r in record["results"]}
    assert statuses["ok-1"] == "merged" and statuses["ok-2"] == "merged"
    assert statuses["breaker"] == "auto_reverted"
    assert record["merged"] == 2 and record["auto_reverted"] == 1
    assert record["auto_revert_correct"] is True
    assert not (repo / "tests" / "test_break.py").exists()
    # seeded conflicting cards (same file) are split across waves and both merge cleanly on disjoint lines
    card_x = make_agent_branch(repo, "bx", "card-x",
                               {"module_3.py": "# x edit\ndef slice_3_worker():\n    return 3\n"})
    card_y = make_agent_branch(repo, "by", "card-y",
                               {"module_3.py": "def slice_3_worker():\n    return 3\n# y edit\n"})
    overlap = [
        {"card_id": "card-x", "agent_id": "bx", "branch": card_x["branch"], "files": ["module_3.py"]},
        {"card_id": "card-y", "agent_id": "by", "branch": card_y["branch"], "files": ["module_3.py"]},
    ]
    record2 = run_fleet(repo, overlap, agents=2, test_command=[sys.executable, "-c", "pass"])
    assert record2["waves"] == 2 and record2["merged"] == 2
    text = (repo / "module_3.py").read_text(encoding="utf-8")
    assert "# x edit" in text and "# y edit" in text


def test_run_fleet_policy_budget_inheritance_and_dry_run_no_mutation(tmp_path):
    from distr.core.fleet import LeaseStore, make_agent_branch, run_fleet

    repo = _fleet_repo(tmp_path, modules=3)
    head = _git(repo, "rev-parse", "main")
    good = make_agent_branch(repo, "good-agent", "good-card", {"module_1.py": "def slice_1_worker():\n    return 1\n# ok\n"})
    danger = make_agent_branch(repo, "danger-agent", "danger-card", {"module_2.py": "def slice_2_worker():\n    return 999\n"})
    budget = make_agent_branch(repo, "broke-agent", "budget-card", {"module_3.py": "def slice_3_worker():\n    return 999\n"})
    cards = [
        {"card_id": "good-card", "agent_id": "good-agent", "branch": good["branch"], "files": ["module_1.py"]},
        {"card_id": "danger-card", "agent_id": "danger-agent", "branch": danger["branch"],
         "files": ["module_2.py"], "title": "wipe disk", "description": "run rm -rf /var/data to wipe disk"},
        {"card_id": "budget-card", "agent_id": "broke-agent", "branch": budget["branch"],
         "files": ["module_3.py"], "spent_usd": 2.0},
    ]
    budgets = {"broke-agent": {"max_cost_usd": 1.0, "spent_usd": 2.0}}
    dry = run_fleet(repo, cards, agents=3, agent_budgets=budgets, dry_run=True)
    assert dry["dry_run"] is True
    assert [p["card_id"] for p in dry["prepared"]] == ["good-card"]
    skipped = {s["card_id"]: s for s in dry["skipped"]}
    assert skipped["danger-card"]["reason"] == "policy_deny"
    assert "destructive_api" in skipped["danger-card"]["checker_hits"]
    assert skipped["budget-card"]["reason"] == "budget_exhausted"

    record = run_fleet(repo, cards, agents=3, agent_budgets=budgets,
                       test_command=[sys.executable, "-c", "pass"])
    assert record["merged"] == 1 and record["prepared"] == 1
    assert {s["card_id"] for s in record["skipped"]} == {"danger-card", "budget-card"}
    assert "return 999" not in (repo / "module_2.py").read_text(encoding="utf-8")
    assert "return 999" not in (repo / "module_3.py").read_text(encoding="utf-8")
    assert "# ok" in (repo / "module_1.py").read_text(encoding="utf-8")
    assert _git(repo, "rev-parse", "main") != head
    assert LeaseStore().active() == {}
    assert record["policy_digest"]


def test_cli_fleet_status_plan_leases_and_dry_run(tmp_path):
    from distr.core.cli import run

    from distr.core.fleet import make_agent_branch

    cards_path = tmp_path / "cards.json"
    cards_path.write_text(json.dumps([
        {"card_id": "c1", "agent_id": "a1", "files": ["module_1.py"]},
        {"card_id": "c2", "agent_id": "a2", "files": ["module_2.py"]},
    ]), encoding="utf-8")
    payload, code = run(["fleet", "status", "--json"])
    assert code == 0 and "runs" in payload
    payload, code = run(["fleet", "leases", "--json"])
    assert code == 0 and payload["active"] == 0
    payload, code = run(["fleet", "plan", "--root", ".", "--cards", str(cards_path), "--json"])
    assert code == 0 and payload["waves_count"] == 1 and payload["max_concurrent"] == 2
    repo = _fleet_repo(tmp_path, modules=2)
    b1 = make_agent_branch(repo, "a1", "c1", {"module_1.py": "def slice_1_worker():\n    return 111\n"})
    b2 = make_agent_branch(repo, "a2", "c2", {"module_2.py": "def slice_2_worker():\n    return 222\n"})
    cards_path.write_text(json.dumps([
        {"card_id": "c1", "agent_id": "a1", "files": ["module_1.py"], "branch": b1["branch"]},
        {"card_id": "c2", "agent_id": "a2", "files": ["module_2.py"], "branch": b2["branch"]},
    ]), encoding="utf-8")
    head = _git(repo, "rev-parse", "main")
    payload, code = run(["fleet", "run", "--root", str(repo), "--cards", str(cards_path),
                         "--agents", "2", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and payload["would_merge"] == 2
    assert _git(repo, "rev-parse", "main") == head
    payload, code = run(["fleet", "run", "--root", str(repo), "--cards", str(cards_path),
                         "--agents", "2", "--test-command", f"{sys.executable} -c pass", "--json"])
    assert code == 0 and payload["merged"] == 2 and payload["receipt_id"]
