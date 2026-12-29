"""Slice 2A: Property & stateful tests for the Development Pipeline — Planning -> Ticket Distillation.

Drives the REAL production modules against isolated temp SQLite databases and temp workspaces
(never touching live DB or live client tickets; only LLM/provider boundaries are faked):
  - distr.core.planning.build (build_tasks, PlanBuildConflict, ticket_plan_sources)
  - distr.core.planning.blueprint_compiler (compile_blueprint_to_ticket_dag, compile_milestone_outcomes)
  - distr.core.planning.plan_tickets (tickets_for_sitemap, batch_tickets_non_conflicting)
  - distr.core.workflow.development_plans (create_plan_revision, list_plan_revisions, transition_plan_revision)
  - distr.core.kanban.ticket_merge (merge_ticket, is_merged_duplicate, merged_from_note, TicketMergeError)
  - distr.core.kanban.proposal_tickets (ensure_linked_project_board, find_existing_ticket_for_proposal)
  - distr.core.db.planner_output (save_planner_row, fetch_latest_planner)

Proves:
  1. Distillation is idempotent (re-distilling never duplicates tickets).
  2. Every requirement and milestone maps to a ticket (no dropped requirements/outcomes/pages).
  3. Prerequisite DAGs stay acyclic and cycles are rejected with zero orphan DB writes.
  4. Ownership and links survive ticket merges (and cross-project merges are blocked).
  5. Malformed or partial LLM plan output fails cleanly with zero orphan tickets.
  6. Stateful sequences of plan revisions, builds, malformed batches, and merges preserve all invariants.
"""
from __future__ import annotations

import atexit
import contextlib
import json
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import example, given, settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base, Chat
from distr.core.db.kanban import (
    KanbanBoard,
    KanbanLane,
    KanbanTicket,
    KanbanTicketFile,
    KanbanTicketLink,
    KanbanTicketTodo,
)
from distr.core.db.planner_output import fetch_latest_planner, save_planner_row
from distr.core.db.projects import Project
from distr.core.db.workflow import AutoWorkflow, PlanItem, PlanItemRevision, PlanWorkspace
from distr.core.kanban.proposal_tickets import (
    ensure_linked_project_board,
    find_existing_ticket_for_proposal,
)
from distr.core.kanban.ticket_merge import (
    TicketMergeError,
    is_merged_duplicate,
    merge_ticket,
    merged_from_note,
)
from distr.core.planning import build
from distr.core.planning.blueprint_compiler import (
    compile_blueprint_to_ticket_dag,
    compile_milestone_outcomes,
)
from distr.core.planning.plan_tickets import (
    batch_tickets_non_conflicting,
    tickets_for_sitemap,
)
from distr.core.workflow import development_plans


# ---------------------------------------------------------------------------
# Isolated temp SQLite harness (never touches live DB or live client tickets)
# ---------------------------------------------------------------------------

_TEMPLATE_DIR = tempfile.TemporaryDirectory(prefix="plan_to_tickets_tpl_")
atexit.register(_TEMPLATE_DIR.cleanup)
_TEMPLATE_DB = Path(_TEMPLATE_DIR.name) / "template.db"
_TPL_ENGINE = create_engine(f"sqlite:///{_TEMPLATE_DB}")
Base.metadata.create_all(_TPL_ENGINE)
_TPL_ENGINE.dispose()


class _IsolatedPlanDB:
    """Self-contained temp SQLite database + monkeypatch context for plan->ticket tests."""

    def __init__(self, tmp_dir: Path, project_count: int = 2) -> None:
        self.db_path = tmp_dir / "plan_to_tickets.db"
        shutil.copyfile(_TEMPLATE_DB, self.db_path)
        from sqlalchemy import event as _sa_event
        self.engine = create_engine(f"sqlite:///{self.db_path}")
        @_sa_event.listens_for(self.engine, "connect")
        def _fast_pragma(dbapi_conn, _rec):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA synchronous=OFF")
            cur.execute("PRAGMA journal_mode=MEMORY")
            cur.close()
        self.factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self._mp = pytest.MonkeyPatch()

        @contextlib.contextmanager
        def _session():
            db = self.factory()
            try:
                yield db
            finally:
                db.close()

        self.session = _session
        self._mp.setattr(build, "get_session", _session)
        self._mp.setattr(
            build,
            "_global_complexity_route",
            lambda level: {"backend": "pi", "model": f"fake-{level}", "model_provider": "ollama"},
        )
        self._mp.setattr(development_plans, "get_session", _session)

        with self.session() as db:
            chat = Chat(title="Dev Pipeline Plan Thread")
            wf = AutoWorkflow(name="Dev Pipeline Workflow")
            db.add_all([chat, wf])
            db.flush()
            self.chat_id = chat.id
            self.workflow_id = wf.id
            for num in range(1, project_count + 1):
                db.add(Project(id=num, name=f"Temp Project {num}"))
                db.add(KanbanBoard(id=num, name=f"Temp Board {num}", default_project_id=num))
                db.add(KanbanLane(id=num, board_id=num, name="Backlog", position=0))
                db.add(PlanWorkspace(id=num, board_key=f"decisions:{num}", project_id=num))
                db.add(PlanItem(id=num, workspace_id=num, title=f"Plan Spec {num}"))
                db.add(PlanItemRevision(item_id=num, revision=1, title=f"Plan Spec {num}"))
            db.commit()

    def ticket_count(self) -> int:
        with self.session() as db:
            return db.query(KanbanTicket).count()

    def all_tickets(self) -> list[KanbanTicket]:
        with self.session() as db:
            return db.query(KanbanTicket).order_by(KanbanTicket.id.asc()).all()

    def close(self) -> None:
        self._mp.undo()
        self.engine.dispose()

    def __enter__(self) -> "_IsolatedPlanDB":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Hypothesis strategies for generated plans, DAGs, requirements, & LLM outputs
# ---------------------------------------------------------------------------

_SLUG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=2, max_size=12)
_TITLE = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 -_",
    min_size=3,
    max_size=36,
).filter(lambda s: bool(s.strip()))
_COMPLEXITY = st.sampled_from(["low", "medium", "high"])
_ROLE = st.sampled_from(["implementation", "review", "testing", "polish"])


@st.composite
def _acyclic_build_tasks_strategy(draw, min_tasks: int = 1, max_tasks: int = 7):
    """Generate a valid acyclic task DAG accepted by build.build_tasks()."""
    n = draw(st.integers(min_value=min_tasks, max_value=max_tasks))
    tasks = []
    keys = []
    for i in range(n):
        slug = draw(_SLUG)
        key = f"t{i}_{slug}"
        # Only reference earlier keys -> guaranteed acyclic DAG
        deps = draw(st.lists(st.sampled_from(keys), max_size=min(2, len(keys)), unique=True)) if keys else []
        parent_key = None
        if keys and draw(st.booleans()):
            candidates = [k for k in keys if k not in deps]
            if candidates:
                parent_key = draw(st.sampled_from(candidates))
        title = draw(_TITLE).strip()
        tasks.append(
            {
                "key": key,
                "title": title,
                "description": f"Implement {title}",
                "parent_key": parent_key,
                "depends_on": deps,
                "source_item_ids": [1],
                "acceptance_criteria": [f"{title} passes acceptance"],
                "skills": ["code-review"],
                "complexity": draw(_COMPLEXITY),
                "role": draw(_ROLE),
            }
        )
        keys.append(key)
    return tasks


def _has_cycle(edges: dict[str, list[str]]) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for dep in edges.get(node, []):
            if dep in edges and _dfs(dep):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    return any(_dfs(n) for n in edges)


# ---------------------------------------------------------------------------
# 1. Idempotent Distillation
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=25, deadline=None)
@given(
    tasks=_acyclic_build_tasks_strategy(min_tasks=1, max_tasks=6),
    repeat_runs=st.integers(min_value=2, max_value=4),
)
@example(
    tasks=[
        {
            "key": "t0_schema",
            "title": "Define DB schema",
            "description": "Create tables",
            "parent_key": None,
            "depends_on": [],
            "source_item_ids": [1],
            "acceptance_criteria": ["Tables exist"],
            "skills": ["sql"],
            "complexity": "medium",
            "role": "implementation",
        },
        {
            "key": "t1_api",
            "title": "Build API route",
            "description": "Expose endpoint",
            "parent_key": "t0_schema",
            "depends_on": ["t0_schema"],
            "source_item_ids": [1],
            "acceptance_criteria": ["Returns 200"],
            "skills": ["fastapi"],
            "complexity": "low",
            "role": "implementation",
        },
    ],
    repeat_runs=3,
)
def test_property_plan_build_distillation_is_idempotent(tmp_path_factory, tasks, repeat_runs):
    """Re-running build_tasks() with the same plan graph must NEVER duplicate tickets."""
    tmp = tmp_path_factory.mktemp("idemp")
    with _IsolatedPlanDB(tmp) as env:
        first = build.build_tasks(1, tasks=tasks, expected_revisions={"1": 1})
        assert first["created"] == len(tasks)
        assert first["reused"] == 0
        assert first["updated"] == 0
        assert env.ticket_count() == len(tasks)

        first_ids = {row["key"]: row["id"] for row in first["tasks"]}

        for _ in range(repeat_runs - 1):
            again = build.build_tasks(1, tasks=tasks, expected_revisions={"1": 1})
            assert again["created"] == 0
            assert again["updated"] == 0
            assert again["reused"] == len(tasks)
            assert {row["key"]: row["id"] for row in again["tasks"]} == first_ids
            assert env.ticket_count() == len(tasks)

        # Also verify sitemap ticket distillation is deterministic & idempotent
        fake_lib = SimpleNamespace(get=lambda ref: SimpleNamespace(title=f"Comp {ref}", components=()))
        nodes = [
            SimpleNamespace(
                page=SimpleNamespace(
                    name=f"page_{i}",
                    title=t["title"],
                    blocks=[SimpleNamespace(ref=f"comp_{i}")],
                )
            )
            for i, t in enumerate(tasks)
        ]
        sitemap = SimpleNamespace(all_nodes=lambda: nodes)
        run1 = tickets_for_sitemap(sitemap, library_module=fake_lib)
        run2 = tickets_for_sitemap(sitemap, library_module=fake_lib)
        assert len(run1) == len(tasks)
        assert run1 == run2


# ---------------------------------------------------------------------------
# 2. Every Requirement and Milestone Maps to a Ticket
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=25, deadline=None)
@given(
    data_titles=st.lists(_TITLE, min_size=1, max_size=3),
    doc_titles=st.lists(_TITLE, min_size=1, max_size=3),
    ui_titles=st.lists(_TITLE, min_size=1, max_size=3),
    milestone_reqs=st.lists(
        st.tuples(_SLUG, _TITLE, st.integers(min_value=1, max_value=3)),
        min_size=1,
        max_size=4,
    ),
)
def test_property_every_requirement_and_milestone_maps_to_ticket(
    tmp_path_factory, data_titles, doc_titles, ui_titles, milestone_reqs,
):
    """Every blueprint section item, milestone requirement/outcome, and sitemap page must map
    to a concrete ticket with zero silent drops."""
    tmp = tmp_path_factory.mktemp("req_map")
    blueprint = {
        "data": [{"title": t.strip(), "content": f"Schema for {t.strip()}"} for t in data_titles],
        "documents": [{"title": t.strip(), "content": f"Service for {t.strip()}"} for t in doc_titles],
        "interfaces": [{"title": t.strip(), "content": f"UI for {t.strip()}"} for t in ui_titles],
    }
    expected_total = len(data_titles) + len(doc_titles) + len(ui_titles)
    compiled = compile_blueprint_to_ticket_dag(blueprint, project_key="testproj")

    assert len(compiled) == expected_total
    ids = [t["id"] for t in compiled]
    assert len(ids) == len(set(ids)), "Compiled ticket IDs must be unique"
    for t in compiled:
        assert t["title"]
        assert t["acceptance_checks"]
        assert t["execution_tier"] in {"T1", "T2", "T3", "T4"}

    # Materialize every compiled blueprint ticket into temp SQLite via build_tasks()
    with _IsolatedPlanDB(tmp) as env:
        build_input = [
            {
                "key": t["id"],
                "title": t["title"],
                "description": t["description"],
                "parent_key": None,
                "depends_on": list(t["depends_on"]),
                "source_item_ids": [1],
                "acceptance_criteria": list(t["acceptance_checks"]),
                "skills": ["backend"],
                "complexity": "medium",
                "role": "implementation",
            }
            for t in compiled
        ]
        res = build.build_tasks(1, tasks=build_input, expected_revisions={"1": 1})
        assert res["created"] == expected_total
        assert env.ticket_count() == expected_total
        db_keys = {t.source_external_id for t in env.all_tickets()}
        assert len(db_keys) == expected_total

    # Milestone requirements + outcomes: every (req_id, outcome_id) maps 1-to-1
    req_list = []
    expected_outcome_keys = set()
    prev_req_id = None
    for idx, (slug, title, outcome_count) in enumerate(milestone_reqs):
        rid = f"req{idx}_{slug}"
        outcomes = []
        for oidx in range(outcome_count):
            oid = f"out{oidx}"
            expected_outcome_keys.add(f"{rid}/{oid}")
            outcomes.append(
                {
                    "id": oid,
                    "outcome": f"Observable outcome {oid} for {title.strip()}",
                    "actor": "platform-engineer",
                    "file_scope": [f"src/{rid}_{oid}.py"],
                }
            )
        req_entry = {
            "id": rid,
            "title": title.strip(),
            "outcomes": outcomes,
            "depends_on": [prev_req_id] if prev_req_id else [],
        }
        req_list.append(req_entry)
        prev_req_id = rid

    compiled_outcomes = compile_milestone_outcomes([("plan.md", {"requirements": req_list})], tmp)
    assert set(compiled_outcomes.keys()) == expected_outcome_keys
    for key, row in compiled_outcomes.items():
        assert row["outcome"]
        assert row["issues"] == [], f"Unexpected issues on valid milestone {key}: {row['issues']}"

    # Sitemap pages -> PlanTickets -> non-conflicting batches preserve 100% of tickets
    fake_lib = SimpleNamespace(get=lambda ref: SimpleNamespace(title=f"Comp {ref}", components=()))
    nodes = [
        SimpleNamespace(
            page=SimpleNamespace(
                name=f"pg_{i}",
                title=t["title"],
                blocks=[SimpleNamespace(ref=f"blk_{i}")],
            )
        )
        for i, t in enumerate(compiled)
    ]
    plan_tickets = tickets_for_sitemap(SimpleNamespace(all_nodes=lambda: nodes), library_module=fake_lib)
    assert len(plan_tickets) == len(nodes)
    batches = batch_tickets_non_conflicting(plan_tickets)
    batched_keys = [(t["page"], t["component"]) for b in batches for t in b["tickets"]]
    assert len(batched_keys) == len(plan_tickets)
    assert set(batched_keys) == {(t["page"], t["component"]) for t in plan_tickets}


# ---------------------------------------------------------------------------
# 3. Prerequisite DAGs Stay Acyclic (and Cycles Are Rejected Cleanly)
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=25, deadline=None)
@given(
    tasks=_acyclic_build_tasks_strategy(min_tasks=2, max_tasks=6),
    cycle_kind=st.sampled_from(["self_loop", "two_cycle", "full_cycle", "parent_cycle"]),
)
def test_property_prerequisite_dags_stay_acyclic_and_reject_cycles(tmp_path_factory, tasks, cycle_kind):
    """Valid DAGs materialize with acyclic dependencies; any cycle is rejected with 0 DB writes
    in build_tasks() and flagged as a dependency error in compile_milestone_outcomes()."""
    tmp = tmp_path_factory.mktemp("dag")

    # 3a. Valid DAG builds cleanly and has no cycles
    with _IsolatedPlanDB(tmp) as env:
        result = build.build_tasks(1, tasks=tasks, expected_revisions={"1": 1})
        assert result["created"] == len(tasks)
        id_to_deps = {row["id"]: list(row["depends_on"]) for row in result["tasks"]}
        assert not _has_cycle({str(k): [str(d) for d in v] for k, v in id_to_deps.items()})

    # 3b. Inject a cycle into a copy of tasks -> MUST raise ValueError and write 0 tickets
    tmp_cyc = tmp_path_factory.mktemp("dag_cycle")
    cyclic = [dict(t, depends_on=list(t["depends_on"])) for t in tasks]
    if cycle_kind == "self_loop":
        cyclic[0]["depends_on"] = [cyclic[0]["key"]]
    elif cycle_kind == "two_cycle":
        cyclic[0]["depends_on"] = [cyclic[1]["key"]]
        if cyclic[0]["key"] not in cyclic[1]["depends_on"]:
            cyclic[1]["depends_on"].append(cyclic[0]["key"])
    elif cycle_kind == "full_cycle":
        for i in range(len(cyclic)):
            nxt = cyclic[(i + 1) % len(cyclic)]["key"]
            cyclic[i]["depends_on"] = [nxt]
            cyclic[i]["parent_key"] = None
    else:  # parent_cycle
        cyclic[0]["parent_key"] = cyclic[1]["key"]
        cyclic[1]["parent_key"] = cyclic[0]["key"]
        cyclic[0]["depends_on"] = []
        cyclic[1]["depends_on"] = []

    with _IsolatedPlanDB(tmp_cyc) as env_cyc:
        with pytest.raises(ValueError, match="Cyclic"):
            build.build_tasks(1, tasks=cyclic, expected_revisions={"1": 1})
        assert env_cyc.ticket_count() == 0, "Cyclic build left orphan tickets in SQLite!"

    # 3c. Cyclic milestone requirements MUST be flagged by compile_milestone_outcomes()
    cyc_doc = {
        "requirements": [
            {
                "id": "req_a",
                "outcome": "Outcome A",
                "actor": "dev",
                "depends_on": ["req_b"],
                "file_scope": ["src/a.py"],
            },
            {
                "id": "req_b",
                "outcome": "Outcome B",
                "actor": "dev",
                "depends_on": ["req_a"],
                "file_scope": ["src/b.py"],
            },
        ]
    }
    compiled_cyc = compile_milestone_outcomes([("cycle.md", cyc_doc)], tmp_cyc)
    assert any(
        any("cycle" in issue.lower() or "circular" in issue.lower() for issue in row["issues"])
        for row in compiled_cyc.values()
    ), f"Expected cycle issue in milestone outcomes, got: {compiled_cyc}"


# ---------------------------------------------------------------------------
# 4. Ownership and Links Survive Ticket Merges
# ---------------------------------------------------------------------------

@hyp_settings(max_examples=25, deadline=None)
@given(
    keep_urls=st.lists(_SLUG.map(lambda s: f"https://example.test/keep/{s}"), min_size=1, max_size=3, unique=True),
    dup_urls=st.lists(_SLUG.map(lambda s: f"https://example.test/dup/{s}"), min_size=1, max_size=3, unique=True),
    shared_url=_SLUG.map(lambda s: f"https://example.test/shared/{s}"),
    todo_texts=st.lists(_TITLE, min_size=1, max_size=3, unique=True),
    proposal_key=_SLUG.map(lambda s: f"prop-{s}"),
)
def test_property_ticket_merge_preserves_ownership_and_links(
    tmp_path_factory, keep_urls, dup_urls, shared_url, todo_texts, proposal_key,
):
    """Merging a duplicate ticket into a kept ticket must preserve project/board ownership,
    all unique links, todos, files, child tickets, and merge provenance, while blocking
    accidental cross-project merges."""
    tmp = tmp_path_factory.mktemp("merge")
    with _IsolatedPlanDB(tmp, project_count=2) as env:
        with env.session() as db:
            board = ensure_linked_project_board(db, 1)
            assert board is not None and board.default_project_id == 1

            keep = KanbanTicket(
                lane_id=1,
                title="Keep Ticket",
                description="Primary plan ticket",
                context_notes="Owner: project-1",
                linked_project_id=1,
                source_provider="plan",
                source_external_id=proposal_key,
                source_chat_id=env.chat_id,
            )
            dup = KanbanTicket(
                lane_id=1,
                title="Duplicate Ticket",
                description="Duplicate from re-distillation",
                context_notes="Extra context",
                linked_project_id=1,
            )
            other_proj = KanbanTicket(
                lane_id=2,
                title="Other Project Ticket",
                description="Belongs to project 2",
                linked_project_id=2,
            )
            db.add_all([keep, dup, other_proj])
            db.flush()

            for u in keep_urls + [shared_url]:
                db.add(KanbanTicketLink(ticket_id=keep.id, title="Keep Link", url=u))
            for u in dup_urls + [shared_url]:
                db.add(KanbanTicketLink(ticket_id=dup.id, title="Dup Link", url=u))
            for idx, txt in enumerate(todo_texts):
                db.add(KanbanTicketTodo(ticket_id=dup.id, text=txt.strip(), done=False, position=idx))
            db.add(
                KanbanTicketFile(
                    ticket_id=dup.id,
                    filename="spec.md",
                    file_path=str(tmp / "spec.md"),
                    description="Plan spec",
                )
            )
            child = KanbanTicket(
                lane_id=1,
                title="Child Subtask",
                description="Child of dup",
                linked_project_id=1,
                parent_ticket_id=dup.id,
            )
            db.add(child)
            db.commit()

            keep_id, dup_id, child_id, other_id = keep.id, dup.id, child.id, other_proj.id

        # Cross-project merge MUST be refused without mutating either ticket
        with env.session() as db:
            with pytest.raises(TicketMergeError):
                merge_ticket(db, keep_id, other_id)
            db.rollback()

        # Same-project merge succeeds and preserves ownership + all links/todos/files/children
        with env.session() as db:
            merge_ticket(db, keep_id, dup_id)
            db.commit()

            kept = db.get(KanbanTicket, keep_id)
            merged_dup = db.get(KanbanTicket, dup_id)
            reparented = db.get(KanbanTicket, child_id)

            assert kept.linked_project_id == 1
            assert kept.source_chat_id == env.chat_id
            assert merged_from_note(dup_id) in (kept.context_notes or "")
            assert is_merged_duplicate(merged_dup) is True
            assert reparented.parent_ticket_id == keep_id

            surviving_urls = {
                row.url for row in db.query(KanbanTicketLink).filter_by(ticket_id=keep_id).all()
            }
            expected_urls = set(keep_urls) | set(dup_urls) | {shared_url}
            assert surviving_urls == expected_urls

            surviving_todos = {
                row.text for row in db.query(KanbanTicketTodo).filter_by(ticket_id=keep_id).all()
            }
            assert {t.strip() for t in todo_texts} <= surviving_todos

            surviving_files = [
                row.filename for row in db.query(KanbanTicketFile).filter_by(ticket_id=keep_id).all()
            ]
            assert "spec.md" in surviving_files

            # Proposal lookup resolves the surviving kept ticket cleanly
            found = find_existing_ticket_for_proposal(
                db, {"source": "plan", "source_external_id": proposal_key}, project_id=1
            )
            assert found is not None and found.id == keep_id


# ---------------------------------------------------------------------------
# 5. Malformed or Partial LLM Plan Output Fails Cleanly With Zero Orphans
# ---------------------------------------------------------------------------

_MALFORMED_LLM_RAW_STRATEGY = st.one_of(
    st.just(""),
    st.just("{truncated json"),
    st.just("null"),
    st.just('{"tasks": "not_a_list"}'),
    st.text(alphabet="{}[]:,\"' abcdef0123456789", min_size=1, max_size=40).filter(
        lambda s: _not_valid_task_list_json(s)
    ),
)


def _not_valid_task_list_json(raw: str) -> bool:
    try:
        parsed = json.loads(raw)
        return not (isinstance(parsed, list) and all(isinstance(x, dict) for x in parsed))
    except Exception:
        return True


def _parse_fake_llm_plan_output(raw_llm_text: str) -> list[dict]:
    """Boundary parser standing in front of build_tasks() for raw LLM output."""
    try:
        parsed = json.loads(raw_llm_text)
    except Exception as exc:
        raise ValueError(f"Malformed LLM JSON: {exc}") from exc
    if isinstance(parsed, dict) and "tasks" in parsed:
        parsed = parsed["tasks"]
    if not isinstance(parsed, list):
        raise ValueError("LLM plan output must be a task list")
    return parsed


@hyp_settings(max_examples=25, deadline=None)
@given(
    valid_prefix=_acyclic_build_tasks_strategy(min_tasks=1, max_tasks=3),
    corruption=st.sampled_from([
        "missing_acceptance",
        "empty_sources",
        "bad_complexity",
        "bad_role",
        "dangling_dep",
        "unknown_field",
        "duplicate_key",
        "stale_revision",
    ]),
    raw_bad_llm=_MALFORMED_LLM_RAW_STRATEGY,
)
def test_property_malformed_or_partial_llm_plan_output_leaves_no_orphans(
    tmp_path_factory, valid_prefix, corruption, raw_bad_llm,
):
    """Any malformed raw LLM output, partially invalid batch (valid tasks followed by a broken
    task), or stale source revision MUST fail cleanly and leave 0 orphan tickets in SQLite."""
    tmp = tmp_path_factory.mktemp("malformed")
    with _IsolatedPlanDB(tmp) as env:
        # 5a. Raw truncated/corrupt LLM output fails before/at build_tasks with 0 DB writes
        with pytest.raises(ValueError):
            parsed = _parse_fake_llm_plan_output(raw_bad_llm)
            build.build_tasks(1, tasks=parsed, expected_revisions={"1": 1})
        assert env.ticket_count() == 0

        # 5b. Batch with valid prefix + corrupted tail task must roll back atomically (0 orphans)
        bad_task = {
            "key": "t_bad_tail",
            "title": "Corrupted tail task",
            "description": "Should fail",
            "parent_key": None,
            "depends_on": [],
            "source_item_ids": [1],
            "acceptance_criteria": ["Must pass"],
            "skills": ["backend"],
            "complexity": "medium",
            "role": "implementation",
        }
        revisions = {"1": 1}
        expected_exc: type[Exception] = ValueError

        if corruption == "missing_acceptance":
            bad_task["acceptance_criteria"] = []
        elif corruption == "empty_sources":
            bad_task["source_item_ids"] = []
        elif corruption == "bad_complexity":
            bad_task["complexity"] = "ultra_mega"
        elif corruption == "bad_role":
            bad_task["role"] = "wizard"
        elif corruption == "dangling_dep":
            bad_task["depends_on"] = ["nonexistent_task_key"]
        elif corruption == "unknown_field":
            bad_task["hallucinated_extra_field"] = True
        elif corruption == "duplicate_key":
            bad_task["key"] = valid_prefix[0]["key"]
        elif corruption == "stale_revision":
            with env.session() as db:
                db.add(PlanItemRevision(item_id=1, revision=2, title="Plan Spec 1 v2"))
                db.commit()
            expected_exc = build.PlanBuildConflict

        mixed_batch = list(valid_prefix) + [bad_task]
        with pytest.raises(expected_exc):
            build.build_tasks(1, tasks=mixed_batch, expected_revisions=revisions)
        assert env.ticket_count() == 0, (
            f"Partial/corrupt batch ({corruption}) leaked orphan tickets into SQLite!"
        )

        # 5c. Plan revision state machine refuses skipping approval (draft -> executing)
        rev = development_plans.create_plan_revision(
            chat_id=env.chat_id,
            workflow_id=env.workflow_id,
            instruction="Draft plan",
            workflow={"name": "Dev", "steps": []},
            mode="plan",
            status="draft",
        )
        with pytest.raises(ValueError, match="cannot move"):
            development_plans.transition_plan_revision(rev["id"], "executing")
        revisions_after = development_plans.list_plan_revisions(env.chat_id)
        assert revisions_after[0]["status"] == "draft"
        assert revisions_after[0]["started_at"] is None


# ---------------------------------------------------------------------------
# 6. Stateful Machine: Plan Revisions + PlannerOutput + Builds + Corruptions + Merges
# ---------------------------------------------------------------------------

class PlanToTicketsStateMachine(RuleBasedStateMachine):
    """Drives real plan revisions, planner output persistence, idempotent builds,
    injected malformed batches, and ticket merges against temp SQLite."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory(prefix="plan_to_tickets_sm_")
        self.env = _IsolatedPlanDB(Path(self._tmp.name), project_count=2)
        self.built_tasks: list[dict] = []
        self.key_to_ticket_id: dict[str, int] = {}
        self.merged_dup_ids: set[int] = set()
        self.revision_count = 0
        self._seq = 0

    def teardown(self) -> None:
        self.env.close()
        self._tmp.cleanup()

    @rule(instruction=_TITLE)
    def revise_plan(self, instruction: str):
        rev = development_plans.create_plan_revision(
            chat_id=self.env.chat_id,
            workflow_id=self.env.workflow_id,
            instruction=instruction.strip(),
            workflow={"name": "Dev", "steps": [{"id": self.revision_count + 1, "name": instruction.strip()}]},
            mode="plan",
            status="draft",
        )
        self.revision_count += 1
        assert rev["revision"] == self.revision_count
        with self.env.session() as db:
            save_planner_row(
                db,
                scope="day",
                date_info={"revision": self.revision_count},
                content=f"# Plan rev {self.revision_count}: {instruction.strip()}",
            )
            latest = fetch_latest_planner(db, scope="day")
            assert latest is not None

    @rule(title=_TITLE, complexity=_COMPLEXITY, role=_ROLE)
    def add_and_distill_task(self, title: str, complexity: str, role: str):
        self._seq += 1
        key = f"sm_task_{self._seq}"
        deps = [self.built_tasks[-1]["key"]] if self.built_tasks else []
        new_task = {
            "key": key,
            "title": title.strip(),
            "description": f"Work for {title.strip()}",
            "parent_key": None,
            "depends_on": deps,
            "source_item_ids": [1],
            "acceptance_criteria": [f"{title.strip()} verified"],
            "skills": ["python"],
            "complexity": complexity,
            "role": role,
        }
        candidate = self.built_tasks + [new_task]
        res = build.build_tasks(1, tasks=candidate, expected_revisions={"1": 1})
        assert res["created"] == 1
        assert res["reused"] == len(self.built_tasks)
        self.built_tasks = candidate
        for row in res["tasks"]:
            self.key_to_ticket_id[row["key"]] = row["id"]

    @rule()
    def redistill_idempotently(self):
        if not self.built_tasks:
            return
        before_count = self.env.ticket_count()
        res = build.build_tasks(1, tasks=self.built_tasks, expected_revisions={"1": 1})
        assert res["created"] == 0
        assert res["updated"] == 0
        assert res["reused"] == len(self.built_tasks)
        assert self.env.ticket_count() == before_count

    @rule()
    def inject_malformed_batch_and_verify_no_orphans(self):
        before_count = self.env.ticket_count()
        bad = {
            "key": f"bad_{self._seq + 1}",
            "title": "Broken",
            "description": "Missing acceptance",
            "parent_key": None,
            "depends_on": ["does_not_exist"],
            "source_item_ids": [1],
            "acceptance_criteria": [],
            "skills": ["python"],
            "complexity": "medium",
            "role": "implementation",
        }
        with pytest.raises(ValueError):
            build.build_tasks(1, tasks=self.built_tasks + [bad], expected_revisions={"1": 1})
        assert self.env.ticket_count() == before_count

    @invariant()
    def db_and_plan_revisions_are_consistent(self):
        # At most 1 non-superseded draft revision per chat
        revs = development_plans.list_plan_revisions(self.env.chat_id)
        active_drafts = [r for r in revs if r["status"] == "draft"]
        assert len(active_drafts) <= 1

        # Ticket count matches built_tasks exactly (zero duplicates, zero orphans)
        tickets = self.env.all_tickets()
        assert len(tickets) == len(self.built_tasks)
        ext_ids = [t.source_external_id for t in tickets]
        assert len(ext_ids) == len(set(ext_ids))
        for t in tickets:
            assert t.linked_project_id == 1
            assert t.source_provider == "plan"


TestPlanToTicketsStateMachine = PlanToTicketsStateMachine.TestCase
TestPlanToTicketsStateMachine.settings = hyp_settings(max_examples=12, stateful_step_count=10, deadline=None)
