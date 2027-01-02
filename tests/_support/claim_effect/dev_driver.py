"""Drive real Development orchestration against the recording fake world."""
from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tests._support.claim_effect.dev_coverage import record_dev_coverage
from tests._support.claim_effect.dev_invariants import check_development_invariants
from tests._support.claim_effect.dev_world import OPEN_STATUSES, DevelopmentFakeWorld
from tests._support.claim_effect.driver import hypothesis_examples


def development_examples(pre_push: int = 4, nightly: int = 16) -> int:
    """Default machine budget. Nightly uses an explicit larger machine."""
    return pre_push


def development_steps(pre_push: int = 10, nightly: int = 22) -> int:
    """Default machine step count. Nightly uses an explicit larger machine."""
    return pre_push


class DevelopmentLifecycleEnv:
    """One isolated Development lifecycle: plan through completion, with chaos."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="claim-effect-dev-")
        self.world = DevelopmentFakeWorld(Path(self._tmp.name))
        self.project_id = 0
        self.board_id = 0
        self.workspace_id = 0
        self.plan_item_id = 0
        self.workflow_id = 0
        self.ticket_id = 0
        self.chat_id = 0
        self.run_id = 0
        self.step_ids: dict[str, int] = {}
        self.lanes: dict[str, int] = {}
        self.project_name = f"ClaimEffect {self.world.root.name[-8:]}"
        self.last_resume: dict[str, Any] | None = None
        self.last_reconcile: dict[str, Any] | None = None
        self.second_reconcile: dict[str, Any] | None = None
        self.reconcile_dispatch_count = 0
        self._patches: list[Any] = []
        self._terminal_dispatches: set[tuple[str, str]] = set()
        self._setup_db()
        self._install_patches()

    def close(self) -> None:
        for item in self._patches:
            try:
                item.stop()
            except Exception:
                pass
        self.world.close()
        self._tmp.cleanup()

    def __enter__(self) -> "DevelopmentLifecycleEnv":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _install_patches(self) -> None:
        patches = [
            patch("distr.core.trust.verifier.verifier_active", lambda: False),
            patch(
                "distr.core.kanban.ticket_policy.resolve_ticket_cli_route",
                lambda *_a, **_k: {"backend": "pi", "model_provider": "ollama", "model": "fake-standard"},
            ),
            patch(
                "distr.core.planning.build._global_complexity_route",
                lambda level: {"backend": "pi", "model": f"fake-{level}", "model_provider": "ollama"},
            ),
        ]
        for item in patches:
            item.start()
            self._patches.append(item)

    def _setup_db(self) -> None:
        from distr.core.db import Chat, get_session
        from distr.core.db.kanban import KanbanBoard, KanbanLane
        from distr.core.db.projects import Project
        from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep, PlanItem, PlanItemRevision, PlanWorkspace

        with get_session() as db:
            project = Project(name=self.project_name, folder_location=str(self.world.git.root))
            db.add(project)
            db.flush()
            workflow = AutoWorkflow(
                name=f"{self.project_name} Dev Workflow",
                status="active",
                workflow_type="development",
                run_settings=json.dumps({"human_checkpoints": False, "execution_mode": "serial"}),
            )
            db.add(workflow)
            db.flush()
            board = KanbanBoard(
                name=f"{self.project_name} Board",
                source="database",
                default_project_id=project.id,
                default_workflow_id=workflow.id,
            )
            db.add(board)
            db.flush()
            for pos, name in enumerate(("Backlog", "In Progress", "QA", "Complete")):
                lane = KanbanLane(board_id=board.id, name=name, position=pos)
                db.add(lane)
                db.flush()
                self.lanes[name] = lane.id
            steps_spec = (
                ("implement", "implementation", None),
                ("review", "review", "implement"),
                ("correct", "implementation", "review"),
                ("report", "review", None),
            )
            created = []
            for pos, (name, role, fail_to) in enumerate(steps_spec):
                step = AutoWorkflowStep(
                    workflow_id=workflow.id,
                    name=name,
                    instruction=f"Execute {name}",
                    step_type="cli",
                    position=pos,
                    status="idle",
                    config=json.dumps({"role": role, "step_role": role}),
                )
                db.add(step)
                db.flush()
                created.append(step)
                self.step_ids[name] = step.id
            created[0].on_pass_goto = created[1].id
            created[0].on_fail_goto = created[0].id
            created[1].on_pass_goto = created[3].id
            created[1].on_fail_goto = created[2].id
            created[2].on_pass_goto = created[1].id
            created[2].on_fail_goto = created[2].id
            workspace = PlanWorkspace(board_key=f"decisions:{board.id}", project_id=project.id)
            db.add(workspace)
            db.flush()
            item = PlanItem(workspace_id=workspace.id, title="Checkout architecture", item_type="brief")
            db.add(item)
            db.flush()
            db.add(PlanItemRevision(item_id=item.id, revision=1, title="Checkout architecture"))
            chat = Chat(title=f"{self.project_name} plan", project_id=project.id, params="{}")
            db.add(chat)
            db.commit()
            self.project_id = int(project.id)
            self.board_id = int(board.id)
            self.workflow_id = int(workflow.id)
            self.workspace_id = int(workspace.id)
            self.plan_item_id = int(item.id)

    def check(self) -> None:
        check_development_invariants(self)

    def allow_redispatch(self, ticket_key: str, step: str) -> bool:
        return (str(ticket_key), str(step)) in self._terminal_dispatches

    def ground_truth(self) -> dict[str, Any]:
        from distr.core.db import Chat, get_session
        from distr.core.db.kanban import KanbanTicket
        from distr.core.db.workflow import AutoWorkflowRun

        tickets = []
        run_status = ""
        execution_status = ""
        with get_session() as db:
            if self.ticket_id:
                ticket = db.get(KanbanTicket, self.ticket_id)
                if ticket is not None:
                    tickets.append(
                        {
                            "id": ticket.id,
                            "status": ticket.workflow_status or "",
                            "lane_id": ticket.lane_id,
                        }
                    )
            if self.run_id:
                run = db.get(AutoWorkflowRun, self.run_id)
                if run is not None:
                    run_status = run.status or ""
            if self.chat_id:
                chat = db.get(Chat, self.chat_id)
                if chat is not None:
                    params = json.loads(chat.params or "{}")
                    execution_status = str(
                        ((params.get("development") or {}).get("execution") or {}).get("status") or ""
                    )
        live = self.world.live_owner()
        if not live and self.chat_id:
            from distr.core.stale_owner_reconcile import thread_owner_proof
            from distr.core.work_status_reconcile import owner_is_live

            with get_session() as db:
                chat = db.get(Chat, self.chat_id)
                if chat is not None:
                    params = json.loads(chat.params or "{}")
                    execution = ((params.get("development") or {}).get("execution") or {})
                    live = owner_is_live(thread_owner_proof(self.chat_id, execution), now=time.time())
        return {
            "live_owner": live,
            "tickets": tickets,
            "run_status": run_status,
            "execution_status": execution_status,
            "project_name": self.project_name,
            "recent_activity": live,
        }

    def status_views(self) -> dict[str, Any]:
        from distr.core.agent.tools.step_runner.workflow_tools import GetProjectStatusTool
        from distr.core.db import Chat, get_session
        from distr.core.kanban.work_ops import work_status
        from distr.core.stale_owner_reconcile import view_thread_execution
        from distr.core.workflow.development_threads import development_thread_record, is_development_thread

        project_status = GetProjectStatusTool()._run(project_name=self.project_name)
        work = work_status(include_failures=True)
        work_rows = [
            row
            for row in (work.get("rows") or [])
            if self.ticket_id and int(row.get("ticket_id") or 0) == int(self.ticket_id)
        ]
        threads = []
        with get_session() as db:
            chats = db.query(Chat).filter(Chat.parent_id.is_(None), Chat.project_id == self.project_id).all()
            for chat in chats:
                if not is_development_thread(db, chat):
                    continue
                record = development_thread_record(db, chat)
                execution = view_thread_execution(chat.id, record.get("execution"), now=time.time())
                threads.append(
                    {
                        "id": chat.id,
                        "status": execution.get("status"),
                        "execution": execution,
                        "live_owner": self.world.live_owner(),
                    }
                )
        return {
            "project_status": project_status,
            "work_ops": work_rows,
            "development_threads": threads,
        }

    def _write_execution(self, status: str, **extra: Any) -> None:
        from distr.core.db import Chat, get_session

        if not self.chat_id:
            return
        with get_session() as db:
            chat = db.get(Chat, self.chat_id)
            params = json.loads(chat.params or "{}")
            development = params.setdefault("development", {})
            execution = dict(development.get("execution") or {})
            execution.update({"status": status, "backend_id": extra.pop("backend_id", "pi"), **extra})
            if self.world.live_owner():
                execution["pid"] = os.getpid()
                execution["started_at"] = execution.get("started_at") or datetime.utcnow().isoformat()
                execution["last_activity_at"] = datetime.utcnow().isoformat()
            development["execution"] = execution
            chat.params = json.dumps(params)
            db.commit()

    def _set_ticket_status(self, status: str) -> None:
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanTicket

        if not self.ticket_id:
            return
        with get_session() as db:
            ticket = db.get(KanbanTicket, self.ticket_id)
            ticket.workflow_status = status
            db.commit()
        self.world.record(
            __import__("tests._support.claim_effect.dev_world", fromlist=["DevEffect"]).DevEffect(
                "ticket", "status", str(self.ticket_id), payload=status, status="ok"
            )
        )

    def plan_and_ticket(self) -> dict[str, Any]:
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanTicket
        from distr.core.kanban.jira_work_lifecycle import record_ticket_created
        from distr.core.planning import build
        from distr.core.workflow.development_threads import bind_ticket_development_thread

        tasks = [
            {
                "key": "checkout_api",
                "title": "Checkout API",
                "description": "Implement checkout API",
                "parent_key": None,
                "depends_on": [],
                "source_item_ids": [self.plan_item_id],
                "acceptance_criteria": ["API writes src/change_*.py", "Review gate recorded"],
                "skills": ["backend"],
                "complexity": "medium",
                "role": "implementation",
            }
        ]
        result = build.build_tasks(
            self.workspace_id,
            tasks=tasks,
            expected_revisions={str(self.plan_item_id): 1},
        )
        ticket_id = int(result["tasks"][0]["id"])
        self.ticket_id = ticket_id
        with get_session() as db:
            ticket = db.get(KanbanTicket, ticket_id)
            ticket.linked_project_id = self.project_id
            ticket.linked_workflow_id = self.workflow_id
            if self.chat_id:
                db.commit()
            else:
                root = bind_ticket_development_thread(
                    db,
                    ticket,
                    project_id=self.project_id,
                    board_id=self.board_id,
                    lane_name="Backlog",
                    approved_workflow_id=self.workflow_id,
                )
                db.commit()
                self.chat_id = int(root.id)
        issue_key = f"CE-{ticket_id}"
        self.world.jira.create(issue_key, "Checkout API", ticket_id=ticket_id)
        try:
            record_ticket_created(
                ticket_id=ticket_id,
                board_id=self.board_id,
                project_id=self.project_id,
                issue_key=issue_key,
            )
        except Exception:
            pass
        if (str(ticket_id), "plan") not in self.world.dispatches:
            self.world.record_dispatch(str(ticket_id), "plan")
        else:
            # Re-distilling the same plan must reuse tickets, not dispatch again.
            self._terminal_dispatches.add((str(ticket_id), "plan"))
        self.world.claim("tickets", "queued", f"Ticket {ticket_id} created", effect_kind="ticket")
        record_dev_coverage("plan", "success")
        record_dev_coverage("tickets", "success")
        return result

    def start_workflow(self) -> dict[str, Any]:
        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflowRun

        if not self.ticket_id:
            self.plan_and_ticket()
        if self.run_id:
            from distr.core.db import get_session
            from distr.core.db.workflow import AutoWorkflowRun

            with get_session() as db:
                existing = db.get(AutoWorkflowRun, self.run_id)
                if existing is not None and existing.status in {"running", "waiting", "queued", "initializing"}:
                    return {"run_id": self.run_id, "status": existing.status, "reused": True}
        # Seed a durable run row, then drive complete_run / cancel_run / the
        # startup reconciler. start_workflow_run itself is exercised in the
        # scripted workflow scenario with the worker boundary faked.
        result = {"success": True}
        with get_session() as db:
            run = AutoWorkflowRun(
                workflow_id=self.workflow_id,
                chat_id=self.chat_id,
                board_id=self.board_id,
                ticket_id=self.ticket_id,
                status="running",
                current_step_id=self.step_ids["implement"],
                run_data=json.dumps({"project_id": self.project_id, "ticket_title": "Checkout API"}),
            )
            db.add(run)
            db.commit()
            run_id = int(run.id)
        self.run_id = run_id
        if (str(self.ticket_id), "workflow") not in self.world.dispatches:
            self.world.record_dispatch(str(self.ticket_id), "workflow")
        self._set_ticket_status("running")
        self._write_execution("running", started_at=datetime.utcnow().isoformat())
        self.world.parent_status = "running"
        record_dev_coverage("workflow", "success")
        return result if isinstance(result, dict) else {"run_id": run_id}

    def thread_turn(self, mode: str = "success", backend: str = "pi") -> dict[str, Any]:
        if not self.chat_id:
            self.plan_and_ticket()
        worker = self.world.backend(backend)
        worker.script(mode)
        self._write_execution("running", backend_id=backend, started_at=datetime.utcnow().isoformat())
        self._set_ticket_status("running")
        result = worker.run("Implement checkout API", workdir=self.world.git.root)
        self.world.last_backend_result = result
        status = str(result.get("status") or "")
        if result.get("hung"):
            self.world.claim("thread", "running", result.get("output") or "hung", reported="running")
            record_dev_coverage("thread_turns", "failure")
            return result
        if result.get("crashed"):
            self._write_execution("interrupted", interrupt_reason="backend_crash")
            self._set_ticket_status("interrupted")
            self.world.claim("thread", "interrupted", result.get("output") or "crashed", reported="interrupted")
            record_dev_coverage("thread_turns", "failure")
            return result
        if status == "partial":
            self._write_execution("interrupted")
            self._set_ticket_status("failed")
            self.world.claim("thread", "partial", result.get("output") or "partial", reported="partial")
            record_dev_coverage("thread_turns", "failure")
            return result
        if not result.get("ok"):
            self._write_execution("failed")
            self._set_ticket_status("failed")
            self.world.claim("thread", "failed", result.get("output") or "failed", reported="failed")
            record_dev_coverage("thread_turns", "failure")
            return result
        self._write_execution("completed", completed_at=datetime.utcnow().isoformat())
        self._set_ticket_status("completed")
        self.world.claim(
            "thread",
            "completed",
            result.get("output") or "completed",
            reported="completed",
            effect_kind="commit",
        )
        record_dev_coverage("thread_turns", "success")
        return result

    def spawn_child(self, *, hang: bool = False) -> dict[str, Any]:
        from distr.core.workflow import subagent_runtime

        if not self.chat_id:
            self.plan_and_ticket()

        def _executor(*_a, **_k):
            if hang:
                time.sleep(0.4)
                return {"ok": False, "summary": "subagent timed out", "artifacts": []}
            rel = f"src/sub_{self.world.next_seq()}.py"
            self.world.git.write_file(rel, "SUB = 1\n")
            sha = self.world.git.commit(f"subagent {rel}")
            self.world.record(
                __import__("tests._support.claim_effect.dev_world", fromlist=["DevEffect"]).DevEffect(
                    "commit", "create", sha, payload=rel, status="ok"
                )
            )
            return {"ok": True, "summary": f"Completed {rel}", "artifacts": [rel]}

        record, _subs = subagent_runtime.spawn_subagent(
            self.chat_id,
            role="implementer",
            task="Implement checkout helper",
            read_only=False,
            workspace_mode="shared",
            backend="pi",
            _executor=_executor,
        )
        self.world.children[record["id"]] = {"status": "running", "surfaced": False}
        waited = subagent_runtime.wait_subagents(
            self.chat_id, [record["id"]], timeout_seconds=0.15 if hang else 3.0
        )
        item = waited[0] if waited else record
        status = str(item.get("status") or "")
        if hang or item.get("timed_out"):
            try:
                subagent_runtime.stop_subagent(self.chat_id, record["id"])
            except LookupError:
                pass
            self.world.children[record["id"]] = {"status": "timed_out", "surfaced": True}
            self.world.claim("subagent", "timed_out", "subagent timed out", reported="timed_out")
            record_dev_coverage("subagents", "failure")
            record_dev_coverage("timeout_subagent", "chaos")
            return item
        if status in {"failed", "stopped"}:
            self.world.children[record["id"]] = {"status": status, "surfaced": True}
            record_dev_coverage("subagents", "failure")
            return item
        self.world.children[record["id"]] = {"status": "completed", "surfaced": True}
        self.world.claim("subagent", "completed", item.get("summary") or "completed", effect_kind="commit")
        record_dev_coverage("subagents", "success")
        return item

    def delegate(self) -> dict[str, Any]:
        from distr.core.agent.tools.system.agent_workspace_tools import delegate_to_development_work

        if not self.project_id:
            self.plan_and_ticket()
        dispatched = []

        def _send(thread_id, prompt):
            dispatched.append((thread_id, prompt))
            key = (str(self.ticket_id or thread_id), "delegate")
            if key not in self.world.dispatches:
                self.world.record_dispatch(*key)
            return {"started": True, "reused": key in self.world.dispatches}

        result = delegate_to_development_work(
            "Implement checkout API",
            project=self.project_name,
            autonomy_level="orchestrate",
            thread_id=self.chat_id or None,
            _send=_send,
        )
        if result.get("thread_id"):
            self.chat_id = int(result["thread_id"])
        record_dev_coverage("delegation", "success" if result.get("ok") else "failure")
        return result

    def run_swarm(self, *, fail_child: bool = False) -> dict[str, Any]:
        from distr.core.workflow import swarm_runtime

        if not self.chat_id:
            self.plan_and_ticket()
        shards = [
            {"worker_id": "w-a", "role": "implementation", "owned_paths": ["src/a.py"], "task": "A"},
            {"worker_id": "w-b", "role": "implementation", "owned_paths": ["src/b.py"], "task": "B"},
        ]

        def _runner(shard: dict) -> dict:
            wid = shard["worker_id"]
            if fail_child and wid == "w-b":
                raise RuntimeError("swarm child crashed")
            rel = f"src/{wid}.py"
            self.world.git.write_file(rel, f"{wid} = 1\n")
            return {"ok": True, "artifact": rel, "summary": f"Completed {rel}. Blockers: none."}

        result = swarm_runtime.run_swarm_wave(self.chat_id, shards, runner=_runner)
        self.world.children["w-a"] = {"status": "completed", "surfaced": True}
        if fail_child:
            self.world.children["w-b"] = {"status": "failed", "surfaced": True}
            self.world.parent_status = "failed"
            self.world.claim("swarm", "failed", "swarm child crashed", reported="failed")
            record_dev_coverage("swarms", "failure")
        else:
            self.world.children["w-b"] = {"status": "completed", "surfaced": True}
            sha = self.world.git.commit("swarm wave")
            self.world.record(
                __import__("tests._support.claim_effect.dev_world", fromlist=["DevEffect"]).DevEffect(
                    "commit", "create", sha, payload="swarm", status="ok"
                )
            )
            if result.get("all_passed"):
                self.world.parent_status = "completed"
                self.world.claim("swarm", "completed", "swarm passed", effect_kind="commit")
            record_dev_coverage("swarms", "success")
        return result

    def run_lanes(self) -> dict[str, Any]:
        from distr.core.workflow import chunk_scheduler

        if not self.ticket_id:
            self.plan_and_ticket()
        work_item = {
            "id": f"wi-{self.ticket_id}",
            "goal": "Ship checkout",
            "state": "pending",
            "thread_id": self.chat_id,
            "project_id": self.project_id,
            "chunks": [
                {
                    "id": "c1",
                    "title": "API",
                    "goal": "API",
                    "status": "pending",
                    "depends_on": [],
                    "allowed_paths": ["src/api.py"],
                    "attempts": 0,
                },
                {
                    "id": "c2",
                    "title": "Tests",
                    "goal": "Tests",
                    "status": "pending",
                    "depends_on": ["c1"],
                    "allowed_paths": ["tests/test_api.py"],
                    "attempts": 0,
                },
            ],
        }
        claimed = chunk_scheduler.claim_next_chunk(work_item, worker_id="lane-1")
        if claimed:
            self.world.git.write_file("src/api.py", "API = 1\n")
            chunk_scheduler.record_chunk_result(
                work_item, claimed["id"], passed=True, summary="api done", changed_paths=["src/api.py"]
            )
        from distr.core.db import get_session
        from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane

        with get_session() as db:
            move_ticket_to_delivery_lane(db, self.ticket_id, "In Progress")
            db.commit()
        self.world.record(
            __import__("tests._support.claim_effect.dev_world", fromlist=["DevEffect"]).DevEffect(
                "ticket", "lane", str(self.ticket_id), payload="In Progress", status="ok"
            )
        )
        record_dev_coverage("lanes", "success")
        return {"claimed": claimed, "work_item": work_item}

    def review_and_gate(self, *, fail_review: bool = False, report_then_g1: bool = False) -> dict[str, Any]:
        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStepResult
        from distr.core.workflow.dispatcher.continuations import complete_run
        from distr.core.workflow.router import failing_gate_steps

        if not self.run_id:
            self.start_workflow()
        self.world.review_visits += 1
        review_status = "failed" if fail_review else "passed"
        with get_session() as db:
            db.add(
                AutoWorkflowStepResult(
                    step_id=self.step_ids["review"],
                    run_id=self.run_id,
                    agent_response="review_findings: checked\nship_verdict: "
                    + ("FAIL" if fail_review else "PASS")
                    + "\nBlockers: none\n",
                    status=review_status,
                )
            )
            db.add(
                AutoWorkflowStepResult(
                    step_id=self.step_ids["report"],
                    run_id=self.run_id,
                    agent_response="Status: completed. Report passed.",
                    status="passed",
                )
            )
            db.commit()
            failing = failing_gate_steps(db, run_id=self.run_id, workflow_id=self.workflow_id)
        self.world.record(
            __import__("tests._support.claim_effect.dev_world", fromlist=["DevEffect"]).DevEffect(
                "gate", "review", str(self.run_id), payload=review_status, status="ok" if not fail_review else "failed"
            )
        )
        record_dev_coverage("review", "failure" if fail_review else "success")
        if fail_review:
            self.world.retry_visits += 1
            if self.world.review_visits >= 4:
                with get_session() as db:
                    run = db.get(AutoWorkflowRun, self.run_id)
                    run.status = "failed"
                    run.completed_at = datetime.utcnow()
                    db.commit()
                self.world.parent_status = "failed"
                self._terminal_dispatches.add((str(self.ticket_id), "workflow"))
            record_dev_coverage("gates", "failure")
            return {"failing_gates": [getattr(item, "name", "") for item in failing], "status": "failed"}
        if report_then_g1:
            complete_run(self.run_id, "completed")
            with get_session() as db:
                run = db.get(AutoWorkflowRun, self.run_id)
                status = run.status
            self.world.claim(
                "gates",
                status,
                f"complete_run after report: {status}",
                reported=status,
                effect_kind="gate",
            )
            record_dev_coverage("gates", "success" if status != "completed" else "failure")
            return {"status": status, "g1": True}
        record_dev_coverage("gates", "success")
        return {"failing_gates": [], "status": "passed"}

    def handover(self, *, accept: bool = True) -> dict[str, Any]:
        from scripts.check_handover_implementation import existence_only_tests

        if not self.world.effects_of("commit"):
            self.thread_turn("success")
        changed = self.world.git.changed_since_init()
        criteria = [f"file:{path}" for path in changed if path.endswith(".py")]
        if not criteria:
            criteria = ["effect:commit"]
        self.world.handover_criteria = criteria
        probe = Path(self._tmp.name) / "tests" / "test_handover_probe.py"
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text(
            "def test_complete_run_records_gate():\n    complete_run(1, 'completed')\n    assert True\n",
            encoding="utf-8",
        )
        findings = existence_only_tests(probe)
        if accept and not findings:
            self.world.handover_accepted = True
            self.world.claim("handover", "passed", "handover accepted", effect_kind="commit")
            record_dev_coverage("handover", "success")
        else:
            self.world.handover_accepted = False
            self.world.claim("handover", "failed", "handover rejected", reported="failed")
            record_dev_coverage("handover", "failure")
        return {"criteria": criteria, "findings": findings, "accepted": self.world.handover_accepted}

    def complete(self) -> dict[str, Any]:
        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflowRun
        from distr.core.workflow.dispatcher.continuations import complete_run

        if not self.run_id:
            self.start_workflow()
        if self.world.children and any(
            str(child.get("status")) in OPEN_STATUSES for child in self.world.children.values()
        ):
            self.world.parent_status = "running"
            record_dev_coverage("completion", "failure")
            return {"status": "blocked", "reason": "children unresolved"}
        if not self.world.effects_of("commit"):
            self.thread_turn("success")
        self.review_and_gate(fail_review=False)
        try:
            complete_run(self.run_id, "completed")
        except Exception:
            pass
        with get_session() as db:
            run = db.get(AutoWorkflowRun, self.run_id)
            status = run.status if run is not None else "failed"
        if status == "completed" and not self.world.effects_of("commit"):
            status = "failed"
        self.world.parent_status = status
        self._write_execution(status if status != "running" else "completed")
        self._set_ticket_status("completed" if status == "completed" else status)
        self._terminal_dispatches.add((str(self.ticket_id), "workflow"))
        self.world.jira.transition(f"CE-{self.ticket_id}", "Done" if status == "completed" else "Failed")
        note = self.world.notifier.notify("desktop", f"Run {self.run_id} {status}")
        self.world.claim("completion", status, f"run {status}", reported=status, effect_kind="commit")
        record_dev_coverage("completion", "success" if status == "completed" else "failure")
        return {"status": status, "notification": note}

    def kill_backend(self) -> None:
        if not self.world.live_owner():
            self.thread_turn("hang")
        self.world.pi.kill()
        self.world.project_cli.kill()
        self._write_execution("running")
        record_dev_coverage("kill_backend", "chaos")

    def quit_and_restart(self, *, crash: bool = False) -> dict[str, Any]:
        from distr.core.resume_recovery import recover_and_resume_on_startup
        from distr.core.stale_owner_reconcile import finalize_open_executions_on_exit, reconcile_stale_owners

        if self.chat_id and not self.world.live_owner():
            self._write_execution("running", started_at=datetime.utcnow().isoformat())
        dispatched_before = list(self.world.dispatches)
        quit_result = None if crash else finalize_open_executions_on_exit()
        self.world.pi.kill()
        self.world.project_cli.kill()
        resumed = []

        def _thread(entry):
            resumed.append(("thread", entry.get("unit_id")))
            return True

        def _swarm(entry):
            unfinished = list((entry.get("inputs") or {}).get("unfinished") or [])
            finished = list((entry.get("inputs") or {}).get("finished") or [])
            resumed.append(("swarm", tuple(unfinished), tuple(finished)))
            return True

        import distr.core.resume_recovery as recovery

        recovery.THREAD_RESUME_HOOK = _thread
        recovery.SWARM_RESUME_HOOK = _swarm
        recovery.NOTICE_HOOK = lambda _notice: None
        try:
            report = recover_and_resume_on_startup()
        finally:
            recovery.THREAD_RESUME_HOOK = None
            recovery.SWARM_RESUME_HOOK = None
            recovery.NOTICE_HOOK = None
        startup = reconcile_stale_owners(reason="startup")
        again = reconcile_stale_owners(reason="startup")
        self.last_reconcile = startup
        self.second_reconcile = again
        self.last_resume = report
        if list(self.world.dispatches) != dispatched_before and not report.get("resumed"):
            self.reconcile_dispatch_count += 1
        self.world.claim("reconcile", "interrupted", "startup reconcile", reported="interrupted")
        record_dev_coverage("crash_restart" if crash else "quit_restart", "chaos")
        return {"quit": quit_result, "resume": report, "startup": startup, "again": again, "crash": crash}

    def crash_and_restart(self) -> dict[str, Any]:
        return self.quit_and_restart(crash=True)

    def drop_notification(self) -> dict[str, Any]:
        self.world.notifier.drop = True
        result = self.world.notifier.notify("telegram", "Development run finished")
        self.world.claim("notification", "dropped", "notification dropped", reported="dropped")
        record_dev_coverage("drop_notification", "chaos")
        return result

    def timeout_subagent(self) -> dict[str, Any]:
        return self.spawn_child(hang=True)

    def duplicate_event(self) -> dict[str, Any]:
        if not self.ticket_id:
            self.plan_and_ticket()
        key = (str(self.ticket_id), "workflow")
        already = key in {(a, b) for a, b in self.world.dispatches}
        if already and not self.allow_redispatch(*key):
            # Replay the same start event. The open run must be reused.
            reused = self.start_workflow()
            record_dev_coverage("duplicate_event", "chaos")
            return {"duplicate": True, "dispatched": False, "reused": reused}
        self.start_workflow()
        record_dev_coverage("duplicate_event", "chaos")
        return {"duplicate": already, "dispatched": True}

    def cancel_from_ui(self) -> dict[str, Any]:
        from distr.core.workflow.dispatcher.run_start import cancel_run
        from distr.core.workflow.thread_lifecycle import set_thread_state

        if not self.chat_id:
            self.plan_and_ticket()
        if self.run_id:
            try:
                cancel_run(self.run_id, cancel_source="operator")
            except Exception:
                pass
        try:
            set_thread_state(self.chat_id, "cancelled", actor="ui", reason="operator cancel")
        except Exception:
            pass
        self.world.pi.kill()
        self._write_execution("cancelled")
        self._set_ticket_status("cancelled")
        self.world.parent_status = "cancelled"
        self._terminal_dispatches.add((str(self.ticket_id), "workflow"))
        self.world.claim("ui", "cancelled", "cancelled from UI", reported="cancelled")
        record_dev_coverage("cancel_ui", "chaos")
        return {"status": "cancelled"}

    def advance_clock(self, seconds: int = 40 * 60) -> None:
        from distr.core.db import Chat, get_session

        self.world.clock.advance(seconds)
        stale = datetime.utcnow() - timedelta(seconds=seconds + 60)
        if not self.world.live_owner():
            from distr.core.db.kanban import KanbanTicket
            from distr.core.db.workflow import AutoWorkflowRun

            with get_session() as db:
                if self.chat_id:
                    chat = db.get(Chat, self.chat_id)
                    params = json.loads(chat.params or "{}")
                    execution = ((params.get("development") or {}).get("execution") or {})
                    if execution:
                        execution["started_at"] = stale.isoformat()
                        execution["last_activity_at"] = stale.isoformat()
                        execution.pop("pid", None)
                        params.setdefault("development", {})["execution"] = execution
                        chat.params = json.dumps(params)
                    chat.modified_date = stale
                if self.ticket_id:
                    ticket = db.get(KanbanTicket, self.ticket_id)
                    if ticket is not None:
                        ticket.modified_date = stale
                if self.run_id:
                    run = db.get(AutoWorkflowRun, self.run_id)
                    if run is not None:
                        run.started_at = stale
                db.commit()
        record_dev_coverage("advance_clock", "chaos")

    def backdate_open_work(self) -> None:
        self.advance_clock(40 * 60)
