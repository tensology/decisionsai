"""Slice 2B: Property & stateful tests for Chunking, Routing, Board Leases, and Lane Tracking.

Drives the REAL production modules against isolated temp SQLite databases and temp workspaces
(never touching live DB or live client tickets; only LLM/provider boundaries are faked):
  - distr.core.workflow.chunk_scheduler (claim_next_chunk, ready_parallel_chunks,
    claim_parallel_chunks, record_chunk_result, expire_stale_leases, evaluate_merge_gate,
    save_work_item, load_work_item, _paths_overlap, PASSED_CHUNK_STATES)
  - distr.core.workflow.board_scheduler (BoardLeaseScheduler, plan_board_waves)
  - distr.core.workflow.chunk_routing (route_tier_for_chunk, chunk_route_assessment, record_chunk_route)
  - distr.core.workflow.chunk_candidates (candidate_config, should_speculate, evaluate_gate)
  - distr.core.workflow.chunk_lanes (patch_paths)
  - distr.core.kanban.thread_lane_tracking (track_work_started, track_work_finished)
  - distr.core.kanban.lane_history (record_lane_change, list_lane_history, current_ticket_lane)

Proves:
  1. No chunk runs before its prerequisites.
  2. No conflicting chunks hold the same lane / overlapping write scope at once.
  3. Every lane transition is recorded in KanbanLaneHistory and synced to DevelopmentWorkItem.
  4. Retries and re-queues never deadlock or drop chunks.
  5. Scheduler state (work item, board leases, and lane tracking) matches SQLite after every step.
"""
from __future__ import annotations

import atexit
import contextlib
import json
import shutil
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from sqlalchemy import create_engine, event as sa_event
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.db.workflow import DevelopmentCommand, DevelopmentWorkItem
from distr.core.kanban import lane_history, thread_lane_tracking
from distr.core.workflow import (
    board_scheduler,
    chunk_candidates,
    chunk_lanes,
    chunk_routing,
    chunk_scheduler,
)

# ---------------------------------------------------------------------------
# Fast 1-time temp SQLite schema template (cleaned up via atexit)
# ---------------------------------------------------------------------------

_TPL_DIR = tempfile.TemporaryDirectory(prefix="chunk_lanes_tpl_")
atexit.register(_TPL_DIR.cleanup)
_TPL_DB = Path(_TPL_DIR.name) / "template.db"
_TPL_ENGINE = create_engine(f"sqlite:///{_TPL_DB}")
Base.metadata.create_all(_TPL_ENGINE)
_TPL_ENGINE.dispose()


class _IsolatedChunkLaneDB:
    """Self-contained temp SQLite DB + temp BoardLeaseScheduler + monkeypatched boundaries."""

    def __init__(self, tmp_dir: Path, work_item: dict) -> None:
        self.tmp_dir = tmp_dir
        self.workspace = tmp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.db_path = tmp_dir / "chunk_lanes.db"
        self.lease_db_path = tmp_dir / "leases.db"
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
        # Isolate all DB access to our temp SQLite
        self._mp.setattr("distr.core.db.get_session", _session)
        # Fake external/UI/provider boundaries only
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
            lambda _ticket, tier, settings=None: {
                "backend": "pi",
                "model_provider": "ollama",
                "model": f"fake-{tier}",
            },
        )
        self._mp.setattr(
            "distr.core.trust.verifier.verifier_active",
            lambda: False,
        )

        self.lease_scheduler = board_scheduler.BoardLeaseScheduler(
            root=self.workspace,
            db_path=self.lease_db_path,
            ttl=300,
        )
        self.project_key = str(self.workspace)

        with self.session() as db:
            db.add(Project(id=1, name="Temp Chunk Project"))
            board = KanbanBoard(id=1, name="Chunk Board", source="database", default_project_id=1)
            db.add(board)
            db.flush()
            self.lanes: dict[str, int] = {}
            for pos, name in enumerate(("Backlog", "In Progress", "QA", "Complete")):
                lane = KanbanLane(board_id=board.id, name=name, position=pos)
                db.add(lane)
                db.flush()
                self.lanes[name] = lane.id

            chat = Chat(project_id=1, title="Chunk & Lane Thread")
            db.add(chat)
            db.flush()
            self.chat_id = chat.id

            ticket = KanbanTicket(
                lane_id=self.lanes["Backlog"],
                title="Chunked Feature Ticket",
                linked_project_id=1,
            )
            db.add(ticket)
            db.flush()
            self.ticket_id = ticket.id

            wi_row = DevelopmentWorkItem(
                chat_id=self.chat_id,
                identity_key=f"ticket:{self.ticket_id}",
                source_type="prompt",
                board_provider="local",
                local_ticket_id=self.ticket_id,
                project_id=1,
                ticket_lane="Backlog",
            )
            db.add(wi_row)
            db.flush()
            self.work_item_row_id = wi_row.id

            work_item["thread_id"] = self.chat_id
            work_item["project_id"] = 1
            work_item["project_folder"] = str(self.workspace)
            cmd = DevelopmentCommand(
                chat_id=self.chat_id,
                content="Execute chunked feature",
                status="running",
                metadata_json=json.dumps({"work_item": work_item}),
            )
            db.add(cmd)
            db.commit()
            self.command_id = cmd.id

    def close(self) -> None:
        self._mp.undo()
        self.engine.dispose()

    def __enter__(self) -> "_IsolatedChunkLaneDB":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Strategies for generated chunk DAGs and file scopes
# ---------------------------------------------------------------------------

_PATH_POOL = [
    "src/auth.py",
    "src/billing.py",
    "src/api/routes.py",
    "src/api/models.py",
    "src/ui/panel.js",
    "tests/test_auth.py",
]


@st.composite
def _chunk_dag_strategy(draw, min_chunks: int = 2, max_chunks: int = 6):
    """Generate a valid acyclic chunk DAG with explicit allowed_paths (some overlapping, some disjoint)."""
    n = draw(st.integers(min_value=min_chunks, max_value=max_chunks))
    chunks = []
    ids = []
    for i in range(n):
        cid = f"c{i}"
        deps = draw(st.lists(st.sampled_from(ids), max_size=min(2, len(ids)), unique=True)) if ids else []
        paths = draw(st.lists(st.sampled_from(_PATH_POOL), min_size=1, max_size=2, unique=True))
        chunks.append(
            {
                "id": cid,
                "title": f"Chunk {cid}",
                "goal": f"Implement {cid}",
                "status": "pending",
                "depends_on": deps,
                "allowed_paths": paths,
                "complexity": draw(st.sampled_from(["light", "standard", "heavy"])),
                "risk": draw(st.sampled_from(["low", "medium", "high"])),
                "attempts": 0,
            }
        )
        ids.append(cid)
    return chunks


# ---------------------------------------------------------------------------
# 1. Core Stateful Machine: Chunk Scheduling + Routing + Board Leases + Lanes
# ---------------------------------------------------------------------------

class ChunkingAndLanesStateMachine(RuleBasedStateMachine):
    """Stateful machine driving chunk_scheduler, board_scheduler, chunk_routing,
    chunk_candidates, thread_lane_tracking, and lane_history over temp SQLite."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory(prefix="chunk_lanes_sm_")
        # Deliberately unsorted: dependent chunk c4 comes FIRST so any broken prereq
        # check is caught on step 1, and conflicting chunks c1/c3 share src/auth.py.
        self.initial_chunks = [
            {
                "id": "c4",
                "title": "Integration",
                "goal": "Wire auth and billing",
                "status": "pending",
                "depends_on": ["c1", "c2", "c3"],
                "allowed_paths": ["src/app.py"],
                "complexity": "standard",
                "risk": "low",
                "attempts": 0,
            },
            {
                "id": "c1",
                "title": "Auth API",
                "goal": "Auth endpoints",
                "status": "pending",
                "depends_on": [],
                "allowed_paths": ["src/auth.py"],
                "complexity": "heavy",
                "risk": "high",
                "attempts": 0,
            },
            {
                "id": "c3",
                "title": "Auth Hardening",
                "goal": "Harden auth (conflicts with c1)",
                "status": "pending",
                "depends_on": [],
                "allowed_paths": ["src/auth.py"],
                "complexity": "standard",
                "risk": "medium",
                "attempts": 0,
            },
            {
                "id": "c2",
                "title": "Billing API",
                "goal": "Billing endpoints",
                "status": "pending",
                "depends_on": [],
                "allowed_paths": ["src/billing.py"],
                "complexity": "light",
                "risk": "low",
                "attempts": 0,
            },
        ]
        self.work_item: dict = {
            "id": "wi-sm-1",
            "goal": "Ship chunked feature",
            "state": "pending",
            "chunks": [dict(c, depends_on=list(c["depends_on"]), allowed_paths=list(c["allowed_paths"])) for c in self.initial_chunks],
        }
        self.env = _IsolatedChunkLaneDB(Path(self._tmp.name), self.work_item)
        self.initial_chunk_ids = [c["id"] for c in self.initial_chunks]
        self.active_leases: dict[str, dict] = {}  # chunk_id -> lease token
        self.expected_lane = "Backlog"
        self.expected_transitions: list[tuple[str | None, str]] = []
        self.work_started_tracked = False
        self.work_finished_tracked = False
        self._worker_seq = 0

    def teardown(self) -> None:
        self.env.close()
        self._tmp.cleanup()

    def _persist(self) -> None:
        chunk_scheduler.save_work_item(self.env.command_id, self.work_item)

    def _sync_expected_lane_from_tracking(self, new_lane: str | None) -> None:
        if isinstance(new_lane, str) and new_lane and new_lane != self.expected_lane:
            self.expected_transitions.append((self.expected_lane, new_lane))
            self.expected_lane = new_lane

    @rule(parallel=st.booleans(), max_workers=st.integers(min_value=1, max_value=4))
    def claim_ready_chunks(self, parallel: bool, max_workers: int):
        self._worker_seq += 1
        worker_id = f"worker-{self._worker_seq}"

        any_running = any(c.get("status") == "running" for c in self.work_item["chunks"])
        if parallel or any_running:
            preview = chunk_scheduler.ready_parallel_chunks(self.work_item, max_workers=max_workers)
            claimed = chunk_scheduler.claim_parallel_chunks(
                self.work_item, worker_id=worker_id, max_workers=max_workers
            )
            assert [c["id"] for c in claimed] == [c["id"] for c in preview]
        else:
            one = chunk_scheduler.claim_next_chunk(self.work_item, worker_id=worker_id)
            claimed = [one] if one is not None else []

        for chunk in claimed:
            cid = chunk["id"]
            # Route chunk via real chunk_routing + chunk_candidates
            assessment = chunk_routing.chunk_route_assessment(self.work_item, chunk, settings={})
            route_rec = chunk_routing.record_chunk_route(self.work_item, cid, assessment=assessment)
            assert route_rec is not None and route_rec["tier"] in {"low", "medium", "high"}
            _ = chunk_candidates.should_speculate(self.work_item, chunk, enabled=True)

            # Acquire real BoardLeaseScheduler lease for this chunk's write scope
            lease = self.env.lease_scheduler.acquire_ticket_leases(
                self.env.project_key, cid, chunk["allowed_paths"]
            )
            assert lease["ok"] is True, f"Disjoint claimed chunk {cid} failed lease: {lease}"
            self.active_leases[cid] = lease

        if claimed and not self.work_started_tracked:
            res = thread_lane_tracking.track_work_started(self.env.chat_id)
            self._sync_expected_lane_from_tracking(res)
            self.work_started_tracked = True

        self._persist()

    @rule()
    def verify_conflicting_lease_is_blocked(self):
        """Attempting to lease an overlapping scope on the same board MUST be refused."""
        if not self.active_leases:
            return
        holder_id = next(iter(self.active_leases))
        holder_chunk = chunk_scheduler.find_chunk(self.work_item, holder_id)
        assert holder_chunk is not None
        paths = holder_chunk["allowed_paths"]

        overlaps = self.env.lease_scheduler.detect_scope_overlaps(self.env.project_key, paths)
        assert overlaps, f"Expected overlap detection for active leased paths {paths}"

        attempt = self.env.lease_scheduler.acquire_ticket_leases(
            self.env.project_key, f"intruder_{holder_id}", paths
        )
        assert attempt["ok"] is False
        assert attempt["conflicts"]

    @rule(data=st.data())
    def complete_running_chunk(self, data):
        running = [c for c in self.work_item["chunks"] if c.get("status") == "running"]
        if not running:
            return
        chunk = data.draw(st.sampled_from(running))
        cid = chunk["id"]
        chunk_scheduler.record_chunk_result(
            self.work_item,
            cid,
            passed=True,
            summary=f"Completed {cid}",
            changed_paths=list(chunk["allowed_paths"]),
            evidence=[{"kind": "test", "passed": True, "summary": "unit tests passed"}],
            verification={"passed": True, "tests_run": True, "checks": ["unit"]},
        )
        assert chunk["status"] == "passed"
        lease = self.active_leases.pop(cid, None)
        if lease is not None:
            released = self.env.lease_scheduler.release_ticket_leases(
                self.env.project_key, cid, lease=lease
            )
            assert released >= 1

        if all(c["status"] in chunk_scheduler.PASSED_CHUNK_STATES for c in self.work_item["chunks"]):
            gate = chunk_scheduler.evaluate_merge_gate(self.work_item)
            assert gate["ok"] is True
            if not self.work_finished_tracked:
                res = thread_lane_tracking.track_work_finished(self.env.chat_id)
                self._sync_expected_lane_from_tracking(res)
                self.work_finished_tracked = True

        self._persist()

    @rule()
    def expire_running_leases_and_requeue(self):
        """Expiring leases re-queues chunks (< max_attempts) or dead-letters (>= max_attempts)."""
        running_before = [c["id"] for c in self.work_item["chunks"] if c.get("status") == "running"]
        if not running_before:
            return
        expired = chunk_scheduler.expire_stale_leases(
            self.work_item,
            now="2099-01-01T00:00:00Z",
            max_attempts=3,
        )
        assert len(expired) == len(running_before)
        for ev in expired:
            cid = ev["chunk_id"]
            lease = self.active_leases.pop(cid, None)
            if lease is not None:
                self.env.lease_scheduler.release_ticket_leases(
                    self.env.project_key, cid, lease=lease
                )
            ch = chunk_scheduler.find_chunk(self.work_item, cid)
            if ev["action"] == "requeued":
                assert ch["status"] == "pending"
            else:
                assert ev["action"] == "dead_letter"
                assert ch["status"] == "failed"
                assert ch.get("dead_letter") is True
        self._persist()

    @rule(target_lane=st.sampled_from(["Backlog", "In Progress", "QA", "Complete"]))
    def explicit_lane_transition(self, target_lane: str):
        """Explicit lane moves via record_lane_change must be persisted and recorded."""
        if target_lane == self.expected_lane:
            return
        with self.env.session() as db:
            ticket = db.get(KanbanTicket, self.env.ticket_id)
            from_lane_name = lane_history.lane_name(db, ticket.lane_id)
            ticket.lane_id = self.env.lanes[target_lane]
            lane_history.record_lane_change(
                db,
                self.env.ticket_id,
                from_lane=from_lane_name,
                to_lane=target_lane,
                actor="scheduler-test",
                reason="property-machine transition",
                source="property-machine",
            )
            db.commit()
        self.expected_transitions.append((from_lane_name, target_lane))
        self.expected_lane = target_lane

    # --- 5 Required Invariants checked after EVERY step ---

    @invariant()
    def invariant_1_no_chunk_runs_before_prerequisites(self):
        by_id = {c["id"]: c for c in self.work_item["chunks"]}
        for chunk in self.work_item["chunks"]:
            if chunk["status"] in ("running", "passed"):
                for dep in chunk.get("depends_on") or []:
                    assert by_id[dep]["status"] in chunk_scheduler.PASSED_CHUNK_STATES, (
                        f"Chunk {chunk['id']} ({chunk['status']}) ran before prereq {dep} "
                        f"({by_id[dep]['status']}) passed!"
                    )

    @invariant()
    def invariant_2_no_conflicting_chunks_hold_same_lane_or_scope(self):
        running = [c for c in self.work_item["chunks"] if c["status"] == "running"]
        for i in range(len(running)):
            for j in range(i + 1, len(running)):
                p1 = chunk_scheduler._chunk_paths(running[i])
                p2 = chunk_scheduler._chunk_paths(running[j])
                assert not chunk_scheduler._paths_overlap(p1, p2), (
                    f"Conflicting chunks {running[i]['id']} ({p1}) and {running[j]['id']} ({p2}) "
                    "running simultaneously!"
                )

    @invariant()
    def invariant_3_every_lane_transition_is_recorded(self):
        with self.env.session() as db:
            history = lane_history.list_lane_history(db, self.env.ticket_id)
            recorded_pairs = list(reversed([(row["from_lane"], row["to_lane"]) for row in history]))
            assert recorded_pairs == self.expected_transitions, (
                f"Lane history mismatch: db={recorded_pairs} vs expected={self.expected_transitions}"
            )
            wi_row = db.get(DevelopmentWorkItem, self.env.work_item_row_id)
            assert wi_row.ticket_lane == self.expected_lane
        assert lane_history.current_ticket_lane(self.env.ticket_id) == self.expected_lane

    @invariant()
    def invariant_4_no_dropped_chunks_and_no_silent_deadlock(self):
        current_ids = [c["id"] for c in self.work_item["chunks"]]
        assert current_ids == self.initial_chunk_ids, "Chunk list mutated or dropped chunks!"
        statuses = {c["status"] for c in self.work_item["chunks"]}
        if "pending" in statuses and "running" not in statuses and "failed" not in statuses and "blocked" not in statuses:
            # At least one pending chunk MUST be claimable (no deadlock on an acyclic DAG)
            by_id = {c["id"]: c for c in self.work_item["chunks"]}
            ready = [
                c for c in self.work_item["chunks"]
                if c["status"] == "pending"
                and all(by_id[d]["status"] in chunk_scheduler.PASSED_CHUNK_STATES for d in c["depends_on"])
            ]
            assert ready, "Deadlock: pending chunks exist with none running/failed and none ready!"

    @invariant()
    def invariant_5_scheduler_state_matches_db(self):
        loaded = chunk_scheduler.load_work_item(self.env.command_id)
        assert loaded is not None
        assert loaded.get("state") == self.work_item.get("state")
        assert [(c["id"], c["status"], int(c.get("attempts") or 0)) for c in loaded["chunks"]] == [
            (c["id"], c["status"], int(c.get("attempts") or 0)) for c in self.work_item["chunks"]
        ]
        # BoardLeaseScheduler SQLite state matches active running leases
        db_leases = self.env.lease_scheduler.active_board_leases(self.env.project_key)
        assert set(db_leases.keys()) == set(self.active_leases.keys())

    @invariant()
    def invariant_6_parent_does_not_complete_while_children_unresolved(self):
        state = str(self.work_item.get("state") or "").strip().lower()
        unresolved = [
            chunk["id"]
            for chunk in self.work_item["chunks"]
            if str(chunk.get("status") or "") not in chunk_scheduler.PASSED_CHUNK_STATES
            and str(chunk.get("status") or "") not in {"failed", "blocked"}
        ]
        if state in {"done", "completed", "passed"}:
            assert not unresolved, f"Work item completed while chunks unresolved: {unresolved}"
        dead = [
            chunk["id"]
            for chunk in self.work_item["chunks"]
            if str(chunk.get("status") or "") in {"failed", "blocked"}
        ]
        if dead and state in {"done", "completed", "passed"}:
            raise AssertionError(f"Dead chunk {dead} was not surfaced before parent completion")


TestChunkingAndLanesStateMachine = ChunkingAndLanesStateMachine.TestCase
TestChunkingAndLanesStateMachine.settings = hyp_settings(max_examples=18, stateful_step_count=14, deadline=None)


# ---------------------------------------------------------------------------
# 2. Property: plan_board_waves respects prerequisites and disjoint file scopes
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=30, deadline=None)
@given(chunks=_chunk_dag_strategy(min_chunks=2, max_chunks=7))
def test_property_board_waves_respect_prerequisites_and_disjoint_scopes(tmp_path_factory, chunks):
    """plan_board_waves() must schedule every acyclic ticket with prerequisites in strictly
    earlier waves and pairwise-disjoint file_scope within every wave."""
    root = tmp_path_factory.mktemp("waves")
    tickets = [
        {
            "id": c["id"],
            "title": c["title"],
            "depends_on": list(c["depends_on"]),
            "file_scope": list(c["allowed_paths"]),
        }
        for c in chunks
    ]
    blocked: dict = {}
    waves = board_scheduler.plan_board_waves(tickets, blocked=blocked, root=root)
    assert blocked == {}, f"Valid acyclic tickets unexpectedly blocked: {blocked}"

    wave_of: dict[str, int] = {}
    for w_idx, wave in enumerate(waves):
        seen_paths: list[set[str]] = []
        for t in wave:
            tid = str(t["id"])
            assert tid not in wave_of, f"Ticket {tid} scheduled twice!"
            wave_of[tid] = w_idx
            scope = {str(p).strip().rstrip("/") for p in t["file_scope"]}
            assert not any(chunk_scheduler._paths_overlap(scope, prev) for prev in seen_paths), (
                f"Overlapping scopes in wave {w_idx}: {wave}"
            )
            seen_paths.append(scope)

    assert set(wave_of.keys()) == {c["id"] for c in chunks}
    for c in chunks:
        for dep in c["depends_on"]:
            assert wave_of[dep] < wave_of[c["id"]], (
                f"Prerequisite {dep} (wave {wave_of[dep]}) not scheduled before {c['id']} (wave {wave_of[c['id']]})"
            )


# ---------------------------------------------------------------------------
# 3. Property: Retries & lease re-queues converge without deadlock or drops
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=25, deadline=None)
@given(
    chunks=_chunk_dag_strategy(min_chunks=2, max_chunks=6),
    expiry_pattern=st.lists(st.booleans(), min_size=1, max_size=10),
)
def test_property_retries_and_requeues_converge_without_deadlock_or_drops(tmp_path_factory, chunks, expiry_pattern):
    """Even when running chunks suffer repeated transient lease expirations (< max_attempts),
    re-queueing must converge to 100% passed with zero dropped chunks and a passing merge gate."""
    tmp = tmp_path_factory.mktemp("retry_conv")
    work_item = {"id": "wi-retry", "goal": "Retry convergence", "state": "pending", "chunks": chunks}
    initial_ids = [c["id"] for c in chunks]

    with _IsolatedChunkLaneDB(tmp, work_item) as env:
        step = 0
        max_steps = len(chunks) * 5 + 5
        while not all(c["status"] in chunk_scheduler.PASSED_CHUNK_STATES for c in work_item["chunks"]):
            step += 1
            assert step <= max_steps, f"Deadlock detected after {step} steps: {work_item}"
            claimed = chunk_scheduler.claim_next_chunk(work_item, worker_id=f"w-{step}")
            assert claimed is not None, f"No chunk claimable while unfinished: {work_item}"
            chunk_scheduler.save_work_item(env.command_id, work_item)

            should_expire = expiry_pattern[(step - 1) % len(expiry_pattern)] and int(claimed.get("attempts") or 0) < 2
            if should_expire:
                expired = chunk_scheduler.expire_stale_leases(
                    work_item, now="2099-01-01T00:00:00Z", max_attempts=3
                )
                assert len(expired) == 1 and expired[0]["action"] == "requeued"
                assert claimed["status"] == "pending"
            else:
                chunk_scheduler.record_chunk_result(
                    work_item,
                    claimed["id"],
                    passed=True,
                    summary="ok",
                    changed_paths=list(claimed["allowed_paths"]),
                    evidence=[{"kind": "test", "passed": True, "summary": "unit tests passed"}],
            verification={"passed": True, "tests_run": True, "checks": ["unit"]},
                )
                assert claimed["status"] == "passed"
            chunk_scheduler.save_work_item(env.command_id, work_item)

        assert [c["id"] for c in work_item["chunks"]] == initial_ids
        gate = chunk_scheduler.evaluate_merge_gate(work_item)
        assert gate["ok"] is True
        reloaded = chunk_scheduler.load_work_item(env.command_id)
        assert reloaded is not None
        assert all(c["status"] == "passed" for c in reloaded["chunks"])


# ---------------------------------------------------------------------------
# 4. Property: Chunk routing, candidate speculation, & patch path extraction
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=30, deadline=None)
@given(
    complexity=st.sampled_from(["light", "low", "standard", "medium", "heavy", "critical", "high"]),
    risk=st.sampled_from(["low", "medium", "high"]),
    rel_paths=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_/", min_size=3, max_size=24).filter(
            lambda p: not p.startswith("/") and not p.endswith("/") and "//" not in p
        ),
        min_size=1,
        max_size=4,
        unique=True,
    ),
)
def test_property_chunk_routing_candidates_and_patch_paths(complexity, risk, rel_paths):
    """High-risk or heavy/critical chunks always route to 'high' tier; patch_paths extracts
    every modified file from a unified git diff without drops."""
    work_item = {"id": "wi-rt", "complexity": complexity, "risk": risk, "chunks": []}
    chunk = {"id": "c0", "title": "Routed chunk", "complexity": complexity, "risk": risk}
    tier = chunk_routing.route_tier_for_chunk(work_item, chunk)
    assert tier in {"low", "medium", "high"}
    if risk == "high" or complexity in {"heavy", "critical", "high"}:
        assert tier == "high"

    cfg = chunk_candidates.candidate_config({"speculative_candidates_enabled": True, "speculative_candidates_count": 2})
    assert cfg["enabled"] is True and cfg["count"] >= 2

    diff_lines = []
    for rp in rel_paths:
        diff_lines.extend([
            f"diff --git a/{rp} b/{rp}",
            f"--- a/{rp}",
            f"+++ b/{rp}",
            "@@ -1 +1 @@",
            "-old",
            "+new",
        ])
    extracted = chunk_lanes.patch_paths("\n".join(diff_lines) + "\n")
    assert set(extracted) == set(rel_paths)


# ---------------------------------------------------------------------------
# 5. Regression Test: claim_next_chunk respects running scopes & unspecified scope
# ---------------------------------------------------------------------------

def test_claim_next_chunk_must_not_claim_overlapping_scope_while_chunk_running():
    """Calling claim_next_chunk() while another chunk is running on the same allowed_paths
    must NOT grant a second conflicting chunk on the same write scope."""
    work_item = {
        "id": "wi-bug-overlap",
        "goal": "Expose claim_next_chunk overlap bug",
        "state": "pending",
        "chunks": [
            {
                "id": "c1",
                "title": "Auth API",
                "goal": "Edit auth",
                "status": "pending",
                "depends_on": [],
                "allowed_paths": ["src/auth.py"],
                "attempts": 0,
            },
            {
                "id": "c2",
                "title": "Auth Hardening",
                "goal": "Also edit auth",
                "status": "pending",
                "depends_on": [],
                "allowed_paths": ["src/auth.py"],
                "attempts": 0,
            },
        ],
    }
    first = chunk_scheduler.claim_parallel_chunks(work_item, worker_id="w1", max_workers=2)
    assert [c["id"] for c in first] == ["c1"]
    second = chunk_scheduler.claim_next_chunk(work_item, worker_id="w2")
    assert second is None, f"claim_next_chunk() granted conflicting chunk {second['id']} while c1 held src/auth.py!"

    # Unspecified scope must also stay on the serial path while c1 is running
    work_item["chunks"].append({
        "id": "c_unscoped",
        "title": "Unscoped",
        "goal": "Unknown write surface",
        "status": "pending",
        "depends_on": [],
        "allowed_paths": [],
        "attempts": 0,
    })
    assert chunk_scheduler.claim_next_chunk(work_item, worker_id="w3") is None
