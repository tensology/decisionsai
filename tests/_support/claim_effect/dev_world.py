"""Recording fake world for the Development claim-versus-effect harness.

Scriptable pi and project-CLI backends, a real temp git repo and worktree,
ticket and Jira boards, a job queue, a notifier, and a clock. Every side
effect is recorded. No live models, accounts, or speech-inject endpoints.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable


GIT_ENV = {
    "GIT_AUTHOR_NAME": "Claim Effect Bot",
    "GIT_AUTHOR_EMAIL": "claim-effect@example.invalid",
    "GIT_COMMITTER_NAME": "Claim Effect Bot",
    "GIT_COMMITTER_EMAIL": "claim-effect@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
}

OPEN_STATUSES = frozenset(
    {"running", "queued", "starting", "initializing", "busy", "in_progress", "executing"}
)
SUCCESS_CLAIMS = frozenset({"done", "passed", "merged", "completed", "complete"})
FAILURE_CLAIMS = frozenset({"failed", "error", "interrupted", "partial", "timed_out", "timeout"})
CANCELLED_STATUSES = frozenset({"cancelled", "canceled", "stopped"})


@dataclass
class DevEffect:
    """One recorded Development side effect."""

    kind: str
    action: str
    target: str
    payload: str = ""
    status: str = "ok"
    extra: dict[str, Any] = field(default_factory=dict)


class FakeClock:
    """Monotonic test clock. Advancing it also backdates stored activity."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2027, 1, 2, 12, 0, 0)

    def now(self) -> datetime:
        return self._now

    def epoch(self) -> float:
        return self._now.replace(tzinfo=timezone.utc).timestamp()

    def iso(self) -> str:
        return self._now.replace(microsecond=0).isoformat()

    def advance(self, seconds: int) -> datetime:
        self._now = self._now + timedelta(seconds=int(seconds))
        return self._now


class FakeCliBackend:
    """Scriptable pi / project CLI backend.

    Modes: success, failure, hang, partial, crash.
    """

    def __init__(self, name: str, world: "DevelopmentFakeWorld") -> None:
        self.name = name
        self.world = world
        self.mode = "success"
        self.alive = False
        self.pid: int | None = None
        self.last_output = ""
        self.session_id: int | None = None

    def script(self, mode: str) -> None:
        self.mode = str(mode or "success")

    def start(self, *, session_id: int | None = None) -> None:
        self.alive = True
        self.pid = os.getpid()
        self.session_id = session_id
        self.world.record(DevEffect("backend", "start", self.name, payload=self.mode, status="ok"))

    def kill(self) -> None:
        was_alive = self.alive
        self.alive = False
        self.pid = None
        if was_alive:
            self.world.record(DevEffect("backend", "kill", self.name, status="interrupted"))

    def run(self, prompt: str, *, workdir: Path) -> dict[str, Any]:
        """Execute one backend turn against the fake git repo."""
        self.start()
        mode = self.mode
        if mode == "hang":
            self.last_output = "backend hung waiting for a model"
            self.world.record(
                DevEffect("backend", "hang", self.name, payload=prompt[:200], status="timeout")
            )
            return {"ok": False, "status": "running", "output": self.last_output, "hung": True}
        if mode == "crash":
            self.kill()
            self.last_output = "backend crashed mid-turn"
            self.world.record(
                DevEffect("backend", "crash", self.name, payload=prompt[:200], status="failed")
            )
            return {"ok": False, "status": "failed", "output": self.last_output, "crashed": True}
        if mode == "failure":
            self.alive = False
            self.pid = None
            self.last_output = "backend failed: injected error"
            self.world.record(
                DevEffect("backend", "run", self.name, payload=prompt[:200], status="failed")
            )
            return {"ok": False, "status": "failed", "output": self.last_output}
        if mode == "partial":
            path = self.world.git.write_file("src/partial.py", "PARTIAL = True\n")
            self.alive = False
            self.pid = None
            self.last_output = "partial output: wrote src/partial.py then stopped"
            self.world.record(
                DevEffect(
                    "files",
                    "change",
                    str(path),
                    payload="partial",
                    status="partial",
                )
            )
            self.world.record(
                DevEffect("backend", "run", self.name, payload=prompt[:200], status="partial")
            )
            return {
                "ok": False,
                "status": "partial",
                "output": self.last_output,
                "files": [str(path)],
            }
        rel = f"src/change_{self.world.next_seq()}.py"
        path = self.world.git.write_file(rel, f"VALUE = {self.world.seq}\n# {prompt[:40]}\n")
        sha = self.world.git.commit(f"implement: {prompt[:60]}")
        self.alive = False
        self.pid = None
        self.last_output = f"Status: completed. Artifact: {rel}. Blockers: none."
        self.world.record(DevEffect("files", "change", rel, payload=sha, status="ok"))
        self.world.record(DevEffect("commit", "create", sha, payload=rel, status="ok"))
        self.world.record(DevEffect("backend", "run", self.name, payload=prompt[:200], status="ok"))
        return {
            "ok": True,
            "status": "completed",
            "output": self.last_output,
            "files": [rel],
            "commit": sha,
            "workdir": str(workdir),
        }


class FakeGit:
    """Real git repo plus an optional worktree, recording commits and diffs."""

    def __init__(self, root: Path, world: "DevelopmentFakeWorld") -> None:
        self.root = Path(root)
        self.world = world
        self.worktree: Path | None = None
        self._init_repo()

    def _run(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, **GIT_ENV}
        return subprocess.run(
            ["git", "-C", str(cwd or self.root), *args],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )

    def _init_repo(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, **GIT_ENV}
        subprocess.run(["git", "init", "-b", "main", str(self.root)], check=True, capture_output=True, env=env)
        (self.root / "README.md").write_text("# Claim-effect repo\n", encoding="utf-8")
        (self.root / "src").mkdir(exist_ok=True)
        (self.root / "src" / "__init__.py").write_text("", encoding="utf-8")
        self._run("add", ".")
        self._run("-c", "commit.gpgsign=false", "commit", "-q", "-m", "init")
        self.world.record(DevEffect("commit", "create", self.head(), payload="init", status="ok"))

    def head(self) -> str:
        return self._run("rev-parse", "HEAD").stdout.strip()

    def write_file(self, relative: str, content: str) -> Path:
        path = (self.worktree or self.root) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def commit(self, message: str) -> str:
        cwd = self.worktree or self.root
        self._run("add", "-A", cwd=cwd)
        status = self._run("status", "--porcelain", cwd=cwd).stdout.strip()
        if not status:
            return self.head()
        self._run("-c", "commit.gpgsign=false", "commit", "-q", "-m", message, cwd=cwd)
        sha = self._run("rev-parse", "HEAD", cwd=cwd).stdout.strip()
        return sha

    def diff_paths(self) -> list[str]:
        out = self._run("diff", "--name-only", "HEAD~1..HEAD").stdout
        paths = [line.strip() for line in out.splitlines() if line.strip()]
        untracked = self._run("ls-files", "--others", "--exclude-standard").stdout
        paths.extend(line.strip() for line in untracked.splitlines() if line.strip())
        return paths

    def changed_since_init(self) -> list[str]:
        out = self._run("diff", "--name-only", "HEAD").stdout
        paths = [line.strip() for line in out.splitlines() if line.strip()]
        committed = self._run("log", "--name-only", "--pretty=format:", "HEAD").stdout
        paths.extend(line.strip() for line in committed.splitlines() if line.strip() and line.strip() != "README.md")
        return sorted(set(paths))

    def add_worktree(self, name: str = "wt") -> Path:
        dest = self.root.parent / name
        if dest.exists():
            return dest
        self._run("worktree", "add", "-b", f"claim-{name}", str(dest), "HEAD")
        self.worktree = dest
        self.world.record(DevEffect("worktree", "add", str(dest), status="ok"))
        return dest


class FakeJiraBoard:
    """In-memory Jira board that records issue transitions."""

    def __init__(self, world: "DevelopmentFakeWorld") -> None:
        self.world = world
        self.issues: dict[str, dict[str, Any]] = {}

    def create(self, key: str, title: str, *, ticket_id: int | None = None) -> dict[str, Any]:
        issue = {"key": key, "title": title, "status": "To Do", "ticket_id": ticket_id}
        self.issues[key] = issue
        self.world.record(DevEffect("jira", "create", key, payload=title, status="ok"))
        return issue

    def transition(self, key: str, status: str) -> dict[str, Any]:
        issue = self.issues[key]
        previous = issue["status"]
        issue["status"] = status
        self.world.record(
            DevEffect("jira", "transition", key, payload=f"{previous}->{status}", status="ok")
        )
        return issue


class FakeNotifier:
    """Records notifications. Drop mode swallows delivery."""

    def __init__(self, world: "DevelopmentFakeWorld") -> None:
        self.world = world
        self.drop = False
        self.sent: list[dict[str, Any]] = []

    def notify(self, channel: str, message: str) -> dict[str, Any]:
        payload = {"channel": channel, "message": message, "dropped": self.drop}
        if self.drop:
            self.world.record(
                DevEffect("notification", "send", channel, payload=message, status="dropped")
            )
            return {"ok": False, "status": "dropped", **payload}
        self.sent.append(payload)
        self.world.record(DevEffect("notification", "send", channel, payload=message, status="ok"))
        return {"ok": True, "status": "delivered", **payload}


class DevelopmentFakeWorld:
    """Hermetic Development world: backends, git, boards, queue, notifier, clock."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.clock = FakeClock()
        self.effects: list[DevEffect] = []
        self.seq = 0
        self._lock = threading.Lock()
        self.git = FakeGit(self.root / "repo", self)
        self.pi = FakeCliBackend("pi", self)
        self.project_cli = FakeCliBackend("project_cli", self)
        self.jira = FakeJiraBoard(self)
        self.notifier = FakeNotifier(self)
        self.queue_db = self.root / "jobs.db"
        self.dispatches: list[tuple[str, str]] = []
        self.claims: list[dict[str, Any]] = []
        self.review_visits = 0
        self.retry_visits = 0
        self.children: dict[str, dict[str, Any]] = {}
        self.parent_status = "idle"
        self.handover_criteria: list[str] = []
        self.handover_accepted = False
        self.last_backend_result: dict[str, Any] = {}
        self.restart_notes: list[str] = []
        self._queue = None

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def record(self, effect: DevEffect) -> None:
        with self._lock:
            self.effects.append(effect)

    def effects_of(self, kind: str, *, status: str | None = "ok") -> list[DevEffect]:
        items = [item for item in self.effects if item.kind == kind]
        if status is None:
            return items
        return [item for item in items if item.status == status]

    def claim(self, surface: str, status: str, text: str, **extra: Any) -> None:
        self.claims.append({"surface": surface, "status": status, "text": text, **extra})

    def record_dispatch(self, ticket_key: str, step: str) -> None:
        self.dispatches.append((str(ticket_key), str(step)))
        self.record(DevEffect("dispatch", "start", f"{ticket_key}:{step}", status="ok"))

    def job_queue(self):
        if self._queue is None:
            from distr.core.agent.job_queue import AgentJobQueue

            self._queue = AgentJobQueue(max_workers=1, db_path=self.queue_db)
        return self._queue

    def enqueue_job(self, title: str, fn: Callable[[], dict[str, Any]] | None = None) -> dict[str, Any]:
        queue = self.job_queue()

        def _work() -> dict[str, Any]:
            if fn is not None:
                return fn()
            return {"ok": True, "summary": title}

        job = queue.enqueue(title, _work, kind="development")
        self.record(DevEffect("job", "enqueue", job.job_id, payload=title, status="ok"))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            snap = {row["job_id"]: row for row in queue.snapshot(limit=20)}
            row = snap.get(job.job_id) or {}
            if row.get("status") not in {"queued", "running"}:
                self.record(
                    DevEffect("job", "finish", job.job_id, payload=title, status=str(row.get("status") or "ok"))
                )
                return row
            time.sleep(0.02)
        return {"job_id": job.job_id, "status": "running", "title": title}

    def backend(self, name: str = "pi") -> FakeCliBackend:
        return self.project_cli if name == "project_cli" else self.pi

    def live_owner(self) -> bool:
        return bool(self.pi.alive or self.project_cli.alive)

    def snapshot_effects(self) -> list[dict[str, Any]]:
        return [
            {
                "kind": item.kind,
                "action": item.action,
                "target": item.target,
                "payload": item.payload,
                "status": item.status,
            }
            for item in self.effects
        ]

    def close(self) -> None:
        self.pi.kill()
        self.project_cli.kill()
        queue = self._queue
        if queue is not None:
            try:
                queue._executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
