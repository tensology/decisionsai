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
    triggers: list[str] = field(default_factory=list)
    hit_count: int = 0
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
            triggers=[str(t).strip() for t in (data.get("triggers") or []) if str(t).strip()],
            hit_count=int(data.get("hit_count") or 0),
            created_at=float(data.get("created_at") or time.time()),
        )


def _norm_tokens(text: str) -> list[str]:
    stop = {"the", "a", "an", "please", "just", "now", "can", "you", "run", "do", "my", "to"}
    toks = re.findall(r"[a-z0-9]+", str(text or "").lower())
    filtered = [t for t in toks if t not in stop]
    return filtered or toks


def _phrase_similarity(utterance: str, candidate: str) -> float:
    u_toks = _norm_tokens(utterance)
    c_toks = _norm_tokens(candidate)
    if not u_toks or not c_toks:
        return 0.0
    if " ".join(u_toks) == " ".join(c_toks):
        return 1.0
    u_set, c_set = set(u_toks), set(c_toks)
    inter = len(u_set & c_set)
    if inter == 0:
        return 0.0
    recall = inter / len(c_set)
    precision = inter / len(u_set)
    return round((2.0 * recall * precision) / max(1e-9, recall + precision), 4)


@dataclass(frozen=True)
class ReplayStepResult:
    line: str
    verdict: GateVerdict
    executed: bool


class RoutineStore:
    """JSON-backed store of saved desktop routines."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def save(
        self,
        name: str,
        commands: Sequence[str],
        *,
        app: str = "",
        description: str = "",
        triggers: Sequence[str] | None = None,
    ) -> DesktopRoutine:
        cleaned = [c.strip() for c in commands if isinstance(c, str) and c.strip()]
        if not cleaned:
            raise ValueError("Routine must contain at least one command")
        slug = _slugify(name)
        trig_list = [str(t).strip() for t in (triggers or ()) if str(t).strip()]
        if name.strip() and name.strip() not in trig_list:
            trig_list.insert(0, name.strip())
        routine = DesktopRoutine(
            slug=slug,
            name=name.strip() or slug,
            commands=cleaned,
            app=app.strip(),
            description=description.strip(),
            triggers=trig_list,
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

    def match(self, utterance: str, *, app: str = "", min_score: float = 0.82) -> DesktopRoutine | None:
        """Deterministically match a spoken utterance to a saved muscle-memory routine (<1ms, 0 LLM calls)."""
        clean = str(utterance or "").strip()
        if len(clean) < 3:
            return None
        app_low = str(app or "").strip().lower()
        best: tuple[float, DesktopRoutine] | None = None
        for routine in self.list_all():
            candidates = list(routine.triggers) or [routine.name]
            score = max((_phrase_similarity(clean, c) for c in candidates), default=0.0)
            if routine.app and app_low:
                if routine.app.lower() == app_low:
                    score = min(1.0, score + 0.05)
                else:
                    score = max(0.0, score - 0.15)
            if score >= min_score and (best is None or score > best[0]):
                best = (score, routine)
        return best[1] if best is not None else None


class RoutineRecorder:
    """Captures verified non-destructive steps during a live turn and compiles them into a DesktopRoutine."""

    _BLOCKED_DESTRUCTIVE = ("delete", "remove", "erase", "trash", "send", "submit", "pay", "purchase", "quit")

    def __init__(self, store: RoutineStore, *, min_steps: int = 2) -> None:
        self.store = store
        self.min_steps = max(2, int(min_steps))
        self._trigger: str = ""
        self._app: str = ""
        self._steps: list[str] = []

    def begin(self, trigger_utterance: str, *, app: str = "") -> None:
        self._trigger = " ".join(str(trigger_utterance or "").split())[:96]
        self._app = str(app or "").strip()
        self._steps.clear()

    def record_step(self, command_line: str) -> bool:
        line = " ".join(str(command_line or "").split())
        if not line:
            return False
        low = line.lower()
        if any(w in low for w in self._BLOCKED_DESTRUCTIVE):
            return False
        self._steps.append(line)
        return True

    def commit(self) -> DesktopRoutine | None:
        if not self._trigger or len(self._steps) < self.min_steps:
            self._steps.clear()
            return None
        routine = self.store.save(
            self._trigger,
            list(self._steps),
            app=self._app,
            description="Auto-compiled Basejump Live muscle-memory routine",
            triggers=[self._trigger],
        )
        self._steps.clear()
        return routine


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
