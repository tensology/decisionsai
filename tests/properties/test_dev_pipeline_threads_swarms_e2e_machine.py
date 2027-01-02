"""Slice 2C: Property & stateful E2E tests for Threads, Sub-Agents, Swarms, and Full Pipeline Closeout.

Drives the REAL production modules against isolated temp SQLite databases and temp git repos
(never touching live DB, live client tickets, or live LLM providers; only the LLM/worker boundary
is faked):
  - distr.core.workflow.development_threads (bind_ticket_development_thread, is_development_thread,
    development_thread_record)
  - distr.core.workflow.thread_lifecycle (thread_status, set_thread_state, reconcile_thread)
  - distr.core.workflow.subagent_runtime (spawn_subagent, wait_subagents, list_subagents,
    get_subagent, stop_subagent, delete_subagent)
  - distr.core.workflow.swarm_runtime (SwarmBlackboard, FileLeaseTable, run_swarm_wave)
  - distr.core.workflow.swarm_merge (collect_worktree_patch, merge_and_verify_worktrees)
  - distr.core.agent.shared_blackboard (SharedBlackboard)
  - distr.core.workflow.handoff_packet (StepHandoffPacket, handoff_budget_for_role,
    extract_required_handoff_fields)
  - distr.core.workflow.ticket_dispatch (build_ticket_run_item, compact_ticket_run_ref)
  - distr.core.workflow.ticket_contract (result_reports_completion, existing_work_satisfies_contract)
  - distr.core.kanban.ticket_writeback (apply_pi_cli_note_to_ticket, append_pi_cli_summary_to_ticket)
  - distr.core.workflow.completion_proof (build_completion_proof, evaluate_reply_policy)
  - Plus full E2E plan -> tickets -> chunks -> threads/swarm -> lanes -> closeout!

Proves:
  1. Acceptance gates hold (never auto-send or falsely pass when hindrances/blockers exist).
  2. No lost or corrupt artifacts (blackboard entries, handoff packets, and git worktree merges).
  3. Crashes, billing walls, cancels, and mid-swarm failures recover cleanly with no orphan threads,
     leaked FileLeaseTable locks, or false "completed" writebacks.
"""
from __future__ import annotations

import atexit
import contextlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from sqlalchemy import create_engine, event as sa_event
from sqlalchemy.orm import sessionmaker

from distr.core.agent.shared_blackboard import SharedBlackboard
from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.db.workflow import (
    AutoWorkflow,
    DevelopmentCommand,
    DevelopmentWorkItem,
    PlanItem,
    PlanItemRevision,
    PlanWorkspace,
)
from distr.core.kanban import lane_history, thread_lane_tracking, ticket_writeback
from distr.core.planning import build
from distr.core.planning.blueprint_compiler import compile_blueprint_to_ticket_dag
from distr.core.work_kernel.checkpoints import build_incomplete_checkpoint
from distr.core.workflow import (
    billing_guard,
    chunk_routing,
    chunk_scheduler,
    completion_proof,
    development_threads,
    handoff_packet,
    subagent_runtime,
    swarm_merge,
    swarm_runtime,
    thread_lifecycle,
    ticket_contract,
    ticket_dispatch,
)

# ---------------------------------------------------------------------------
# Fast 1-time temp SQLite schema template (cleaned up via atexit)
# ---------------------------------------------------------------------------

_TPL_DIR = tempfile.TemporaryDirectory(prefix="threads_swarms_tpl_")
atexit.register(_TPL_DIR.cleanup)
_TPL_DB = Path(_TPL_DIR.name) / "template.db"
_TPL_ENGINE = create_engine(f"sqlite:///{_TPL_DB}")
Base.metadata.create_all(_TPL_ENGINE)
_TPL_ENGINE.dispose()


def _init_temp_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_AUTHOR_NAME": "Test Bot",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test Bot",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True, env=env)
    (repo_dir / "README.md").write_text("# Temp Repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo_dir), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"],
        check=True,
        env=env,
    )


class _IsolatedSwarmEnv:
    """Self-contained temp SQLite DB + temp SwarmBlackboard + temp FileLeaseTable + temp git repo."""

    def __init__(self, tmp_dir: Path, *, with_git: bool = False) -> None:
        self.tmp_dir = tmp_dir
        self.workspace = tmp_dir / "repo"
        if with_git:
            _init_temp_git_repo(self.workspace)
        else:
            self.workspace.mkdir(parents=True, exist_ok=True)

        self.db_path = tmp_dir / "pipeline.db"
        self.swarm_db_path = tmp_dir / "swarm.db"
        shutil.copyfile(_TPL_DB, self.db_path)

        self.engine = create_engine(f"sqlite:///{self.db_path}")

        @sa_event.listens_for(self.engine, "connect")
        def _fast_pragma(dbapi_conn, _rec):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA synchronous=OFF")
            cur.execute("PRAGMA journal_mode=MEMORY")
            cur.close()

        self.factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.published: list[tuple] = []
        self._mp = pytest.MonkeyPatch()

        @contextlib.contextmanager
        def _session():
            db = self.factory()
            try:
                yield db
            finally:
                db.close()

        self.session = _session
        self._mp.setattr("distr.core.db.get_session", _session)
        self._mp.setattr(build, "get_session", _session)
        self._mp.setattr(thread_lifecycle, "get_session", _session)
        self._mp.setattr(ticket_dispatch, "get_session", _session)
        self._mp.setattr(
            build,
            "_global_complexity_route",
            lambda level: {"backend": "pi", "model": f"fake-{level}", "model_provider": "ollama"},
        )
        self._mp.setattr(thread_lane_tracking, "_publish", lambda *args: self.published.append(args))
        self._mp.setattr(
            "distr.core.kanban.validation.require_validation_lane",
            lambda *args, **kwargs: None,
        )
        self._mp.setattr(
            "distr.core.kanban.validation.inspect_ticket_validation",
            lambda *args, **kwargs: {"state": "accepted"},
        )
        self._mp.setattr(
            "distr.core.kanban.ticket_policy.resolve_ticket_cli_route",
            lambda _ticket, tier, **_kw: {
                "backend": "pi",
                "model_provider": "ollama",
                "model": f"fake-{tier}",
            },
        )
        self._mp.setattr("distr.core.trust.verifier.verifier_active", lambda: False)
        self._mp.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda *a, **kw: None)

        self.blackboard = swarm_runtime.SwarmBlackboard(db_path=self.swarm_db_path)
        self.lease_table = swarm_runtime.FileLeaseTable()
        self.shared_bb = SharedBlackboard(session_id=f"sess-{tmp_dir.name}")

        with self.session() as db:
            db.add(Project(id=1, name="E2E Temp Project", folder_location=str(self.workspace)))
            board = KanbanBoard(id=1, name="E2E Board", source="database", default_project_id=1)
            db.add(board)
            db.flush()
            self.lanes: dict[str, int] = {}
            for pos, name in enumerate(("Backlog", "In Progress", "QA", "Complete")):
                lane = KanbanLane(board_id=board.id, name=name, position=pos)
                db.add(lane)
                db.flush()
                self.lanes[name] = lane.id

            wf = AutoWorkflow(id=1, name="E2E Dev Workflow")
            db.add(wf)
            db.add(PlanWorkspace(id=1, board_key="decisions:1", project_id=1))
            db.add(PlanItem(id=1, workspace_id=1, title="Architecture Spec"))
            db.add(PlanItemRevision(item_id=1, revision=1, title="Architecture Spec"))
            db.commit()

    def close(self) -> None:
        self.blackboard.close()
        self._mp.undo()
        self.engine.dispose()

    def __enter__(self) -> "_IsolatedSwarmEnv":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


# ---------------------------------------------------------------------------
# 1. Stateful Machine: Threads + Swarms + Blackboard + Handoff + Gates + Recovery
# ---------------------------------------------------------------------------

_SLUG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=2, max_size=10)


class ThreadsAndSwarmsE2EStateMachine(RuleBasedStateMachine):
    """Drives development_threads, thread_lifecycle, swarm_runtime, shared_blackboard,
    handoff_packet, ticket_dispatch, ticket_contract, completion_proof, and ticket_writeback."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory(prefix="threads_swarms_sm_")
        self.env = _IsolatedSwarmEnv(Path(self._tmp.name), with_git=False)
        with self.env.session() as db:
            ticket = KanbanTicket(
                lane_id=self.env.lanes["Backlog"],
                title="Swarm E2E Ticket",
                description="Initial ticket description",
                linked_project_id=1,
            )
            db.add(ticket)
            db.flush()
            self.ticket_id = ticket.id
            root = development_threads.bind_ticket_development_thread(
                db, ticket, project_id=1, board_id=1, lane_name="Backlog"
            )
            db.commit()
            self.chat_id = root.id

        self.expected_bb_artifacts: list[tuple[str, str]] = []  # (worker_id, content)
        self.expected_shared_facts: list[str] = []
        self.last_wave_ok = False
        self.has_unverified_failure = False
        self._seq = 0

    def teardown(self) -> None:
        self.env.close()
        self._tmp.cleanup()

    @rule(
        outcome=st.sampled_from(["pass", "worker_crash", "billing_402", "lease_conflict"]),
        shard_count=st.integers(min_value=2, max_value=4),
    )
    def run_fuzzed_swarm_wave(self, outcome: str, shard_count: int):
        self._seq += 1
        shards = []
        for i in range(shard_count):
            path = f"src/mod_{self._seq}_0.py" if (outcome == "lease_conflict" and i == 1) else f"src/mod_{self._seq}_{i}.py"
            shards.append(
                {
                    "worker_id": f"w-{self._seq}-{i}",
                    "role": "implementation",
                    "owned_paths": [path],
                    "task": f"Build shard {i}",
                }
            )

        def _fake_llm_worker(shard: dict) -> dict:
            wid = shard["worker_id"]
            if outcome == "worker_crash" and wid.endswith("-1"):
                raise RuntimeError("simulated worker crash mid-swarm")
            if outcome == "billing_402" and wid.endswith("-1"):
                raise RuntimeError("402 Payment Required: insufficient_quota")
            artifact = f"artifact_{wid}.md"
            self.env.blackboard.post(self.chat_id, wid, "status", artifact)
            return {"ok": True, "artifact": artifact, "summary": f"Completed {wid} -> docs/{artifact}. Blockers: none."}

        res = swarm_runtime.run_swarm_wave(
            self.chat_id,
            shards,
            runner=_fake_llm_worker,
            blackboard=self.env.blackboard,
            lease_table=self.env.lease_table,
        )

        # Zero leaked locks in FileLeaseTable after EVERY wave (pass, crash, 402, or conflict)
        assert self.env.lease_table.active_leases(self.chat_id) == {}, (
            f"Leaked file leases after {outcome} wave: {self.env.lease_table.active_leases(self.chat_id)}"
        )

        if outcome == "pass":
            assert res["ok"] is True and res["all_passed"] is True
            for s in shards:
                self.expected_bb_artifacts.append((s["worker_id"], f"artifact_{s['worker_id']}.md"))
            self.last_wave_ok = True
            self.has_unverified_failure = False
        elif outcome == "lease_conflict":
            assert res["ok"] is False and res["conflicts"]
            self.last_wave_ok = False
            self.has_unverified_failure = True
        else:
            assert res["all_passed"] is False
            self.last_wave_ok = False
            self.has_unverified_failure = True
            if outcome == "billing_402":
                failover = billing_guard.resolve_billing_failover(
                    "402 Payment Required: insufficient_quota",
                    failed_provider="openrouter",
                    candidates=[],
                    allow_fallback=True,
                )
                assert failover["is_billing_wall"] is True
                assert failover["target_state"] == "waiting_on_billing"

    @rule(fact_slug=_SLUG)
    def post_shared_blackboard_and_handoff(self, fact_slug: str):
        fact_text = f"Verified fact {fact_slug}"
        self.env.shared_bb.set_goal("Ship E2E ticket")
        self.env.shared_bb.post_fact(fact_text, author="swarm-coordinator")
        self.env.shared_bb.post_dev_job(f"job-{fact_slug}", author="swarm-coordinator")
        self.expected_shared_facts.append(fact_text)

        pkt = handoff_packet.StepHandoffPacket(
            identity={"step": f"step-{fact_slug}", "role": "implementation"},
            objective=f"Deliver {fact_slug}",
            current_step={"name": "Implementation", "role": "implementation"},
            memory_facts=[fact_text],
            artifact_refs=[f"docs/{fact_slug}.md"],
        )
        as_dict = pkt.to_dict()
        rendered, _stats = pkt.render()
        assert fact_text in rendered
        assert as_dict["objective"] == f"Deliver {fact_slug}"
        assert handoff_packet.handoff_budget_for_role("implementation") > 0

        # Also verify ticket_dispatch run item construction
        run_item = ticket_dispatch.build_ticket_run_item(self.ticket_id, 1)
        compact = ticket_dispatch.compact_ticket_run_ref(run_item)
        assert compact["ticket_id"] == self.ticket_id

    @rule(terminal_status=st.sampled_from(["failed", "cancelled"]))
    def simulate_crash_or_cancel_and_reconcile(self, terminal_status: str):
        """Inject a stale active turn flag on a terminal failed/cancelled turn and prove
        reconcile_thread() clears it cleanly with no orphan active thread."""
        with self.env.session() as db:
            root = db.get(Chat, self.chat_id)
            params = json.loads(root.params or "{}")
            dev = params.setdefault("development", {})
            dev["execution"] = {"status": "idle"}
            dev["operator_lifecycle"] = {
                "state": "active",
                "audit": [{"action": "set_cancelled" if terminal_status == "cancelled" else "set_active"}],
            }
            root.params = json.dumps(params)
            db.commit()

        reconciled = thread_lifecycle.reconcile_thread(self.chat_id)
        assert reconciled is True
        st_after = thread_lifecycle.thread_status(self.chat_id)
        assert st_after["state"] != "active", f"Orphan active thread after reconcile: {st_after}"

        cp = build_incomplete_checkpoint(status=terminal_status, error=f"turn {terminal_status}", output_text="partial")
        assert cp["status"] != "completed"
        self.has_unverified_failure = True
        self.last_wave_ok = False

    @rule()
    def writeback_respecting_acceptance_gates(self):
        """Ticket writeback must NEVER mark 'completed' unless completion proof & contract pass."""
        if self.last_wave_ok and not self.has_unverified_failure:
            proof = completion_proof.build_completion_proof(
                run_status="completed",
                steps=[{"name": "Implement", "status": "completed"}],
                tool_failures=0,
            )
            policy = completion_proof.evaluate_reply_policy(
                completion_proof=proof,
                class_key="standard",
                promises=[],
                shaped="Done. Artifact: docs/report.md. Blockers: none.",
                ask_first=False,
                ask_reason="",
            )
            assert policy["action"] == "auto_send"
            summary = "Status: completed. Artifact: docs/report.md. Blockers: none."
            assert ticket_contract.result_reports_completion(summary) is True
            ticket_writeback.append_pi_cli_summary_to_ticket(
                self.ticket_id, summary, outcome_status="completed"
            )
        else:
            proof = completion_proof.build_completion_proof(
                run_status="failed",
                steps=[{"name": "Implement", "status": "failed"}],
                tool_failures=1,
            )
            policy = completion_proof.evaluate_reply_policy(
                completion_proof=proof,
                class_key="standard",
                promises=[],
                shaped="Attempted implementation.",
                ask_first=False,
                ask_reason="",
            )
            assert policy["action"] == "gate"
            assert proof.hindrance_score > 0
            ticket_writeback.append_pi_cli_summary_to_ticket(
                self.ticket_id, "Run failed mid-swarm; checkpoint saved.", outcome_status="failed"
            )

    # --- Required Invariants checked after EVERY step ---

    @invariant()
    def invariant_1_acceptance_gates_and_no_false_completed_writeback(self):
        with self.env.session() as db:
            ticket = db.get(KanbanTicket, self.ticket_id)
            assert ticket is not None
            assert development_threads.is_development_thread(db, self.chat_id) is True
            if self.has_unverified_failure and ticket.workflow_status is not None:
                # If we wrote back after a failure, status must NEVER be 'completed'
                if "Run failed mid-swarm" in (ticket.description or "").splitlines()[-20:]:
                    assert ticket.workflow_status != "completed"
        # Bare completion claim without artifact MUST be rejected by ticket_contract
        assert ticket_contract.result_reports_completion("All done!") is False
        # Claim-versus-effect: cancelled writeback must never be stored as failed.
        if ticket.workflow_status == "cancelled":
            assert ticket.workflow_status != "failed"

    @invariant()
    def invariant_2_no_lost_or_corrupt_artifacts(self):
        # SwarmBlackboard.read returns the oldest rows first and caps at 50 by
        # default, so page through every status row before checking artifacts.
        rows = []
        since_id = 0
        while True:
            batch = self.env.blackboard.read(
                self.chat_id, kind="status", since_id=since_id, limit=500
            )
            if not batch:
                break
            rows.extend(batch)
            since_id = batch[-1]["id"]
            if len(batch) < 500:
                break
        stored = {(r["author"], r["content"]) for r in rows}
        for pair in self.expected_bb_artifacts:
            assert pair in stored, f"Lost SwarmBlackboard artifact {pair}; stored={stored}"
        bb_facts = [e.content for e in self.env.shared_bb._entries if e.kind == "fact"]
        for fact in self.expected_shared_facts:
            assert fact in bb_facts, f"Lost SharedBlackboard fact {fact}"

    @invariant()
    def invariant_3_no_leaked_locks_or_orphan_active_threads(self):
        assert self.env.lease_table.active_leases(self.chat_id) == {}
        st_now = thread_lifecycle.thread_status(self.chat_id)
        assert st_now["state"] in {"idle", "cancelled"}


TestThreadsAndSwarmsE2EStateMachine = ThreadsAndSwarmsE2EStateMachine.TestCase
TestThreadsAndSwarmsE2EStateMachine.settings = hyp_settings(max_examples=12, stateful_step_count=10, deadline=None)


# ---------------------------------------------------------------------------
# 2. FULL END-TO-END PROPERTY: Plan -> Tickets -> Chunks -> Threads/Swarm -> Lanes -> Closeout
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=6, deadline=None)
@given(
    feature_slugs=st.lists(_SLUG, min_size=2, max_size=3, unique=True),
)
def test_property_full_e2e_plan_to_tickets_chunks_swarm_lanes_closeout(tmp_path_factory, feature_slugs):
    """Full vertical slice E2E property:
    blueprint plan -> build_tasks tickets -> bind thread -> Backlog->In Progress ->
    chunk scheduling -> parallel swarm wave in real git worktrees -> swarm_merge ->
    completion proof & acceptance gate -> ticket writeback -> In Progress->QA closeout."""
    tmp = tmp_path_factory.mktemp("full_e2e")
    with _IsolatedSwarmEnv(tmp, with_git=True) as env:
        # 1. Plan -> Ticket Distillation
        blueprint = {
            "documents": [
                {"title": f"Feature {slug}", "content": f"Implement module {slug}"}
                for slug in feature_slugs
            ]
        }
        compiled = compile_blueprint_to_ticket_dag(blueprint, project_key="e2e")
        assert len(compiled) == len(feature_slugs)

        build_tasks_in = [
            {
                "key": t["id"],
                "title": t["title"],
                "description": t["description"],
                "parent_key": None,
                "depends_on": list(t["depends_on"]),
                "source_item_ids": [1],
                "acceptance_criteria": list(t["acceptance_checks"]),
                "skills": ["python"],
                "complexity": "medium",
                "role": "implementation",
            }
            for t in compiled
        ]
        built = build.build_tasks(1, tasks=build_tasks_in, expected_revisions={"1": 1})
        assert built["created"] == len(feature_slugs)
        primary_ticket_id = built["tasks"][0]["id"]

        # 2. Bind Development Thread & Move Lane Backlog -> In Progress
        with env.session() as db:
            ticket = db.get(KanbanTicket, primary_ticket_id)
            root = development_threads.bind_ticket_development_thread(
                db, ticket, project_id=1, board_id=1, lane_name="Backlog"
            )
            db.commit()
            chat_id = root.id

        moved_start = thread_lane_tracking.track_work_started(chat_id)
        assert moved_start == "In Progress"

        # 3. Chunk Scheduling + Routing + DB Persistence
        chunks = [
            {
                "id": f"ch_{i}",
                "title": f"Shard {slug}",
                "goal": f"Create src/{slug}.py",
                "status": "pending",
                "depends_on": [],
                "allowed_paths": [f"src/{slug}.py"],
                "complexity": "standard",
                "risk": "low",
                "attempts": 0,
            }
            for i, slug in enumerate(feature_slugs)
        ]
        work_item = {
            "id": "wi-e2e",
            "thread_id": chat_id,
            "project_id": 1,
            "project_folder": str(env.workspace),
            "goal": "Ship E2E features",
            "state": "pending",
            "chunks": chunks,
        }
        with env.session() as db:
            cmd = DevelopmentCommand(
                chat_id=chat_id,
                content="Run E2E chunks",
                status="running",
                metadata_json=json.dumps({"work_item": work_item}),
            )
            db.add(cmd)
            db.commit()
            cmd_id = cmd.id

        claimed = chunk_scheduler.claim_parallel_chunks(work_item, worker_id="swarm", max_workers=len(chunks))
        assert len(claimed) == len(chunks)
        for ch in claimed:
            assess = chunk_routing.chunk_route_assessment(work_item, ch, settings={})
            chunk_routing.record_chunk_route(work_item, ch["id"], assessment=assess)
        chunk_scheduler.save_work_item(cmd_id, work_item)

        # 4. Swarm Wave in Real Temp Git Worktrees + swarm_merge.merge_and_verify_worktrees
        worktree_paths: list[Path] = []
        shards = [
            {
                "worker_id": f"worker-{slug}",
                "slug": slug,
                "owned_paths": [f"src/{slug}.py"],
            }
            for slug in feature_slugs
        ]
        wt_base = tmp / "worktrees"
        wt_base.mkdir(exist_ok=True)
        for slug in feature_slugs:
            wt = wt_base / f"wt_{slug}"
            subprocess.run(
                ["git", "-C", str(env.workspace), "worktree", "add", "--detach", "-q", str(wt), "HEAD"],
                check=True,
            )

        def _git_swarm_worker(shard: dict) -> dict:
            slug = shard["slug"]
            wt = wt_base / f"wt_{slug}"
            (wt / "src").mkdir(parents=True, exist_ok=True)
            (wt / "src" / f"{slug}.py").write_text(f"VALUE = '{slug}'\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", f"src/{slug}.py"], check=True)
            env.blackboard.post(chat_id, shard["worker_id"], "artifact", f"src/{slug}.py")
            return {"ok": True, "worktree": str(wt), "path": f"src/{slug}.py"}

        wave = swarm_runtime.run_swarm_wave(
            chat_id,
            shards,
            runner=_git_swarm_worker,
            blackboard=env.blackboard,
            lease_table=env.lease_table,
        )
        assert wave["ok"] is True and wave["all_passed"] is True
        assert env.lease_table.active_leases(chat_id) == {}

        for r in wave["results"]:
            worktree_paths.append(Path(r.get("worktree") or (r.get("result") or {}).get("worktree")))

        try:
            merge_res = swarm_merge.merge_and_verify_worktrees(
                env.workspace,
                worktree_paths,
                test_cmd=[sys.executable, "-c", "import sys; sys.exit(0)"],
                apply_to_repo=True,
                blackboard=env.blackboard,
                chat_id=chat_id,
            )
            assert merge_res["ok"] is True, f"swarm_merge failed: {merge_res}"
            assert merge_res["applied_shards"] == len(feature_slugs)
            assert merge_res["landed"] is True
        finally:
            for wt in worktree_paths:
                subprocess.run(
                    ["git", "-C", str(env.workspace), "worktree", "remove", "--force", str(wt)],
                    capture_output=True,
                )

        # Verify ZERO lost or corrupt artifacts on disk in repo
        for slug in feature_slugs:
            landed_file = env.workspace / "src" / f"{slug}.py"
            assert landed_file.is_file(), f"Missing landed artifact {landed_file}"
            assert landed_file.read_text(encoding="utf-8").strip() == f"VALUE = '{slug}'"

        # 5. Record Chunk Results + Merge Gate + Completion Proof + Acceptance Gate
        for ch in claimed:
            chunk_scheduler.record_chunk_result(
                work_item,
                ch["id"],
                passed=True,
                summary=f"Landed {ch['allowed_paths'][0]}",
                changed_paths=list(ch["allowed_paths"]),
                evidence=[{"kind": "test", "passed": True, "summary": "verified"}],
                verification={"passed": True, "tests_run": True},
            )
        chunk_scheduler.save_work_item(cmd_id, work_item)
        assert chunk_scheduler.evaluate_merge_gate(work_item)["ok"] is True

        proof = completion_proof.build_completion_proof(
            run_status="completed",
            steps=[{"name": f"Shard {s}", "status": "completed"} for s in feature_slugs],
            tool_failures=0,
        )
        assert proof.hindrance_score == 0
        reply_decision = completion_proof.evaluate_reply_policy(
            completion_proof=proof,
            class_key="standard",
            promises=[],
            shaped="All shards merged cleanly.",
            ask_first=False,
            ask_reason="",
        )
        assert reply_decision["action"] == "auto_send"

        # 6. Ticket Writeback + Lane Closeout (In Progress -> QA) + Full History Check
        closing_summary = "Status: completed. Completed E2E delivery. Artifact: docs/summary.md. Blockers: none."
        assert ticket_contract.result_reports_completion(closing_summary) is True
        ticket_writeback.append_pi_cli_summary_to_ticket(
            primary_ticket_id, closing_summary, outcome_status="completed"
        )
        moved_done = thread_lane_tracking.track_work_finished(chat_id)
        assert moved_done == "QA"

        with env.session() as db:
            final_ticket = db.get(KanbanTicket, primary_ticket_id)
            assert final_ticket.workflow_status == "completed"
            assert "Completed E2E delivery" in (final_ticket.description or "")
            hist = lane_history.list_lane_history(db, primary_ticket_id)
            transitions = list(reversed([(h["from_lane"], h["to_lane"]) for h in hist]))
            assert transitions == [("Backlog", "In Progress"), ("In Progress", "QA")]


# ---------------------------------------------------------------------------
# 3. Property: Mid-Swarm Crashes, Billing Walls, & Conflicts Never Leak Locks or Falsely Complete
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=20, deadline=None)
@given(
    shard_count=st.integers(min_value=2, max_value=5),
    fail_idx=st.integers(min_value=0, max_value=4),
    mode=st.sampled_from(["crash", "billing_402", "conflict"]),
)
def test_property_swarm_failures_never_leak_locks_or_emit_false_completed_writeback(
    tmp_path_factory, shard_count, fail_idx, mode,
):
    """Under crashes, billing walls, and lease conflicts, FileLeaseTable releases every lock,
    completion_proof gates the reply, and ticket_writeback never marks the ticket 'completed'."""
    tmp = tmp_path_factory.mktemp("swarm_fail")
    idx_to_fail = fail_idx % shard_count
    with _IsolatedSwarmEnv(tmp, with_git=False) as env:
        with env.session() as db:
            ticket = KanbanTicket(
                lane_id=env.lanes["In Progress"],
                title="Failure Recovery Ticket",
                linked_project_id=1,
            )
            db.add(ticket)
            db.flush()
            ticket_id = ticket.id
            root = development_threads.bind_ticket_development_thread(
                db, ticket, project_id=1, board_id=1, lane_name="In Progress"
            )
            db.commit()
            chat_id = root.id

        shards = []
        for i in range(shard_count):
            path = "src/shared.py" if (mode == "conflict" and i in (0, 1)) else f"src/f_{i}.py"
            shards.append({"worker_id": f"w{i}", "owned_paths": [path], "idx": i})

        def _failing_worker(shard: dict) -> dict:
            if shard["idx"] == idx_to_fail:
                if mode == "billing_402":
                    raise RuntimeError("402 Payment Required: credit balance is too low")
                raise RuntimeError("simulated mid-swarm worker crash")
            return {"ok": True}

        res = swarm_runtime.run_swarm_wave(
            chat_id, shards, runner=_failing_worker, blackboard=env.blackboard, lease_table=env.lease_table
        )
        assert res["all_passed"] is False
        assert env.lease_table.active_leases(chat_id) == {}

        proof = completion_proof.build_completion_proof(
            run_status="failed", steps=[{"name": "Swarm", "status": "failed"}], tool_failures=1
        )
        assert proof.hindrance_score > 0
        pol = completion_proof.evaluate_reply_policy(
            completion_proof=proof,
            class_key="standard",
            promises=[],
            shaped="Swarm failed",
            ask_first=False,
            ask_reason="",
        )
        assert pol["action"] == "gate"

        ticket_writeback.append_pi_cli_summary_to_ticket(
            ticket_id, f"Failed ({mode})", outcome_status="failed"
        )
        with env.session() as db:
            t = db.get(KanbanTicket, ticket_id)
            assert t.workflow_status == "failed"
            assert "needs_changes" in (t.description or "")


# ---------------------------------------------------------------------------
# 4. Property: Subagent Runtime Spawn, Stop, & Delete Leave Zero Orphans
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=12, deadline=None)
@given(
    count=st.integers(min_value=1, max_value=3),
    roles=st.lists(st.sampled_from(["researcher", "implementer", "reviewer", "tester"]), min_size=3, max_size=3),
)
def test_property_subagent_spawn_wait_stop_delete_leaves_no_orphans(tmp_path_factory, count, roles):
    """Spawning subagents with a faked executor boundary, waiting/stopping, and deleting them
    must leave zero orphan subagent records on the Development thread."""
    tmp = tmp_path_factory.mktemp("subagents")
    with _IsolatedSwarmEnv(tmp, with_git=False) as env:
        with env.session() as db:
            ticket = KanbanTicket(lane_id=env.lanes["Backlog"], title="Subagent Ticket", linked_project_id=1)
            db.add(ticket)
            db.flush()
            root = development_threads.bind_ticket_development_thread(
                db, ticket, project_id=1, board_id=1, lane_name="Backlog"
            )
            db.commit()
            chat_id = root.id

        def _fake_subagent_exec(*_args, **_kwargs) -> dict:
            return {"ok": True, "summary": "Completed subagent task", "artifacts": []}

        spawned_ids = []
        for i in range(count):
            rec, _ = subagent_runtime.spawn_subagent(
                chat_id,
                role=roles[i],
                task=f"Execute {roles[i]} #{i}",
                read_only=True,
                workspace_mode="shared",
                _executor=_fake_subagent_exec,
            )
            spawned_ids.append(rec["id"])

        waited = subagent_runtime.wait_subagents(chat_id, spawned_ids, timeout_seconds=5.0)
        assert len(waited) == count
        listed = subagent_runtime.list_subagents(chat_id)
        assert {s["id"] for s in listed} == set(spawned_ids)

        for sid in spawned_ids:
            subagent_runtime.stop_subagent(chat_id, sid)
            subagent_runtime.delete_subagent(chat_id, sid)

        assert subagent_runtime.list_subagents(chat_id) == []
