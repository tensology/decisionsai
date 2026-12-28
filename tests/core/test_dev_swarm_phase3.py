"""Phase 3 tests: SwarmBlackboard, FileLeaseTable, parallel wave fan-out, and speculative racing."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from distr.core.workflow.dev_delegate_tools import delegate_batch
from distr.core.workflow.swarm_runtime import (
    FileLeaseTable,
    SwarmBlackboard,
    race_subagents,
    run_swarm_wave,
)


def test_swarm_blackboard_post_delta_read_and_clear(tmp_path: Path):
    with SwarmBlackboard(db_path=tmp_path / "swarm.db") as board:
        m1 = board.post(10, "coordinator", "contract", "Split API and UI")
        m2 = board.post(10, "worker-1", "interface_change", "Added /api/v2/health")
        board.post(11, "other", "status", "Unrelated thread")

        all_10 = board.read(10)
        assert [m["id"] for m in all_10] == [m1["id"], m2["id"]]

        delta = board.read(10, since_id=m1["id"])
        assert len(delta) == 1
        assert delta[0]["kind"] == "interface_change"

        assert board.clear(10) == 2
        assert board.read(10) == []
        assert len(board.read(11)) == 1


def test_file_lease_table_enforces_atomic_exclusive_ownership():
    leases = FileLeaseTable()
    r1 = leases.acquire(7, "worker-a", ["./src/api.py", "src/db.py"])
    assert r1["ok"] is True

    # Overlapping lease must fail atomically without partially acquiring src/ui.py
    r2 = leases.acquire(7, "worker-b", ["src/ui.py", "src/api.py"])
    assert r2["ok"] is False
    assert r2["conflicts"] == {"src/api.py": "worker-a"}
    assert "src/ui.py" not in leases.active_leases(7)

    # Releasing worker-a frees the paths for worker-b
    assert leases.release(7, "worker-a") == 2
    r3 = leases.acquire(7, "worker-b", ["src/ui.py", "src/api.py"])
    assert r3["ok"] is True


def test_run_swarm_wave_runs_in_parallel_and_blocks_lease_collisions(tmp_path: Path):
    leases = FileLeaseTable()
    with SwarmBlackboard(db_path=tmp_path / "swarm.db") as board:
        # Conflicting shards rejected before running any worker
        called = []
        conflict = run_swarm_wave(
            20,
            [
                {"worker_id": "w1", "task": "Edit A", "owned_paths": ["app.py"]},
                {"worker_id": "w2", "task": "Edit B", "owned_paths": ["app.py"]},
            ],
            runner=lambda s: called.append(s) or {"ok": True},
            blackboard=board,
            lease_table=leases,
        )
        assert conflict["ok"] is False
        assert conflict["conflicts"] == {"app.py": "w1"}
        assert called == []
        assert leases.active_leases(20) == {}

        # Non-overlapping shards run concurrently and release leases cleanly
        barrier = threading.Barrier(3, timeout=3.0)

        def parallel_runner(shard):
            barrier.wait()
            return {"ok": True, "summary": f"done {shard['worker_id']}"}

        wave = run_swarm_wave(
            20,
            [
                {"worker_id": "w1", "task": "Shard 1", "owned_paths": ["a.py"]},
                {"worker_id": "w2", "task": "Shard 2", "owned_paths": ["b.py"]},
                {"worker_id": "w3", "task": "Shard 3", "owned_paths": ["c.py"]},
            ],
            runner=parallel_runner,
            blackboard=board,
            lease_table=leases,
        )
        assert wave["all_passed"] is True
        assert [r["worker_id"] for r in wave["results"]] == ["w1", "w2", "w3"]
        assert leases.active_leases(20) == {}


def test_race_subagents_picks_first_verified_winner_and_cancels_losers(tmp_path: Path):
    slow_cancelled = threading.Event()

    def race_runner(strategy, cancel_event):
        if strategy["worker_id"] == "fast-good":
            time.sleep(0.02)
            return {"ok": True, "verified": True, "patch": "clean"}
        if strategy["worker_id"] == "fast-bad":
            return {"ok": True, "verified": False, "patch": "broken"}
        # Slow candidate watches cancel_event
        if cancel_event.wait(timeout=2.0):
            slow_cancelled.set()
        return {"ok": False, "verified": False}

    with SwarmBlackboard(db_path=tmp_path / "race.db") as board:
        outcome = race_subagents(
            30,
            [
                {"worker_id": "fast-bad"},
                {"worker_id": "fast-good"},
                {"worker_id": "slow-other"},
            ],
            runner=race_runner,
            verifier=lambda r: bool(r.get("verified")),
            blackboard=board,
        )

    assert outcome["ok"] is True
    assert outcome["winner"]["worker_id"] == "fast-good"
    assert slow_cancelled.wait(timeout=1.0)


def test_delegate_batch_runs_shards_via_swarm_wave(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("DECISIONS_SWARM_DB", str(tmp_path / "batch.db"))
    res = delegate_batch(
        [
            {"worker_id": "api", "instruction": "Inspect API", "owned_paths": ["api.py"]},
            {"worker_id": "ui", "instruction": "Inspect UI", "owned_paths": ["ui.py"]},
        ],
        chat_id=99,
        _runner=lambda s: {"ok": True, "summary": s["instruction"]},
    )
    assert res["ok"] is True
    assert res["all_passed"] is True
    assert len(res["results"]) == 2
