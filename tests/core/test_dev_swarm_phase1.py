"""Phase 1 tests: Laya 5-tier complexity classifier, Earned Autonomy ratchets, and WarmWorktreePool wiring."""

from __future__ import annotations

import subprocess
from pathlib import Path

from distr.core.laya_runtime import classify_execution_tier
from distr.core.workflow import subagent_runtime


def test_classify_execution_tier_maps_t0_through_t4():
    t0 = classify_execution_tier({"difficulty": 0.2, "needs_tools": False, "is_sensitive": False}, file_count_hint=0)
    assert t0["tier"] == "T0"
    assert t0["recommended_swarm_size"] == 0
    assert t0["use_worktree"] is False

    t1 = classify_execution_tier({"difficulty": 0.6, "needs_tools": True, "is_sensitive": False}, file_count_hint=1)
    assert t1["tier"] == "T1"
    assert t1["recommended_swarm_size"] == 1
    assert t1["use_worktree"] is False

    t2 = classify_execution_tier({"difficulty": 1.4, "needs_tools": True, "is_sensitive": False}, file_count_hint=2)
    assert t2["tier"] == "T2"
    assert t2["use_worktree"] is True
    assert t2["require_blind_verifier"] is False

    t3 = classify_execution_tier({"difficulty": 1.1, "needs_tools": True, "is_sensitive": True}, file_count_hint=2)
    assert t3["tier"] == "T3"
    assert t3["require_blind_verifier"] is True

    t4 = classify_execution_tier({"difficulty": 2.8, "needs_tools": True, "is_sensitive": False}, file_count_hint=8)
    assert t4["tier"] == "T4"
    assert t4["use_swarm_blackboard"] is True
    assert t4["recommended_swarm_size"] >= 3


def test_classify_execution_tier_respects_earned_autonomy_ratchet_and_streamline():
    # Low trust score ratchets T1 -> T2 and requires blind verification
    ratcheted = classify_execution_tier(
        {"difficulty": 0.6, "needs_tools": True, "is_sensitive": False},
        trust_profile={"score": 55, "autonomy_mode": "strict"},
    )
    assert ratcheted["tier"] == "T2"
    assert ratcheted["use_worktree"] is True
    assert ratcheted["require_blind_verifier"] is True

    # High streamlined trust score demotes routine T2 -> T1
    streamlined = classify_execution_tier(
        {"difficulty": 1.3, "needs_tools": True, "is_sensitive": False},
        file_count_hint=2,
        trust_profile={"score": 95, "autonomy_mode": "streamlined"},
    )
    assert streamlined["tier"] == "T1"
    assert streamlined["use_worktree"] is False


def test_subagent_runtime_uses_warm_worktree_pool_and_cleans_up(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    try:
        warmed = subagent_runtime.warm_project_worktree_pool(str(repo))
        assert warmed >= 1

        mode, wt_path = subagent_runtime._maybe_create_worktree(
            str(repo), 42, "sub-1", requested_mode="worktree", read_only=False
        )
        assert mode == "worktree"
        assert wt_path is not None
        assert Path(wt_path).is_dir()

        # Mutate inside isolated worktree; main repo must remain untouched
        (Path(wt_path) / "README.md").write_text("modified\n", encoding="utf-8")
        assert (repo / "README.md").read_text(encoding="utf-8") == "hello\n"

        diff_summary = subagent_runtime._cleanup_worktree(str(repo), wt_path)
        assert "README.md" in diff_summary
        assert not Path(wt_path).exists()
    finally:
        subagent_runtime.shutdown_worktree_pools()


def test_subagent_swarm_concurrency_capacity_configured():
    assert subagent_runtime.MAX_CONCURRENT_SUBAGENTS >= 3
    assert subagent_runtime.MAX_SWARM_SUBAGENTS >= 6
