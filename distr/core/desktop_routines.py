"""Deterministic, replayable desktop routines with mandatory SafetyGate re-checks.

Adapted from Freefall 0.3.0's ``tasks/routines.py`` (MIT) for DecisionsAI:
- Any successful desktop/voice task can be saved as a reusable JSON routine
  (zero LLM cost on replay).
- Every step is ALWAYS re-evaluated by ``SafetyGate`` on replay (so a routine
  containing a send/delete/quit action always asks again) and acquires
  ``desktop_acting_lease`` to prevent cursor collisions.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
import time
from typing import Any, Awaitable, Callable, Sequence

from distr.core.safety.acting_lease import desktop_acting_lease
from distr.core.safety.commands import Command, parse_command_line
from distr.core.safety.computer_gate import GateVerdict, SafetyGate


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return slug[:64] or "routine"


@dataclass
class DesktopRoutine:
    slug: str
    name: str
    commands: list[str]
    app: str = ""
    description: str = ""
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DesktopRoutine":
        return cls(
            slug=str(data.get("slug") or _slugify(str(data.get("name") or "routine"))),
            name=str(data.get("name") or "Untitled Routine"),
            commands=[str(c) for c in (data.get("commands") or []) if str(c).strip()],
            app=str(data.get("app") or ""),
            description=str(data.get("description") or ""),
            created_at=float(data.get("created_at") or time.time()),
        )


@dataclass(frozen=True)
class ReplayStepResult:
    line: str
    verdict: GateVerdict
    executed: bool


class RoutineStore:
    """JSON-backed store of saved desktop routines."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def save(self, name: str, commands: Sequence[str], *, app: str = "", description: str = "") -> DesktopRoutine:
        cleaned = [c.strip() for c in commands if isinstance(c, str) and c.strip()]
        if not cleaned:
            raise ValueError("Routine must contain at least one command")
        slug = _slugify(name)
        routine = DesktopRoutine(
            slug=slug,
            name=name.strip() or slug,
            commands=cleaned,
            app=app.strip(),
            description=description.strip(),
        )
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"{slug}.json"
        path.write_text(json.dumps(routine.to_dict(), indent=2), encoding="utf-8")
        return routine

    def load(self, slug: str) -> DesktopRoutine | None:
        path = self.root / f"{_slugify(slug)}.json"
        if not path.is_file():
            return None
        return DesktopRoutine.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def list_all(self) -> list[DesktopRoutine]:
        if not self.root.is_dir():
            return []
        out: list[DesktopRoutine] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                out.append(DesktopRoutine.from_dict(json.loads(path.read_text(encoding="utf-8"))))
            except Exception:
                continue
        return out


async def replay_routine(
    routine: DesktopRoutine,
    *,
    gate: SafetyGate,
    executor: Callable[[Command], Awaitable[None]],
    confirm_callback: Callable[[Command, GateVerdict], Awaitable[bool]] | None = None,
    owner: str = "routine-replay",
) -> list[ReplayStepResult]:
    """Replay ``routine`` deterministically (0 LLM calls) with mandatory SafetyGate checks."""
    results: list[ReplayStepResult] = []
    with desktop_acting_lease.hold(owner, task_label=routine.name):
        for line in routine.commands:
            cmd = parse_command_line(line)
            if cmd is None:
                continue
            verdict = await gate.evaluate(cmd)
            if verdict.decision == "deny":
                results.append(ReplayStepResult(line=line, verdict=verdict, executed=False))
                break
            if verdict.decision == "confirm":
                approved = await confirm_callback(cmd, verdict) if confirm_callback is not None else False
                if not approved:
                    results.append(ReplayStepResult(line=line, verdict=verdict, executed=False))
                    break
            await executor(cmd)
            results.append(ReplayStepResult(line=line, verdict=verdict, executed=True))
    return results
