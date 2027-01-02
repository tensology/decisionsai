"""Per-stage coverage registry for the Development claim-versus-effect suite."""
from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path


STAGES = (
    "plan",
    "tickets",
    "workflow",
    "thread_turns",
    "subagents",
    "delegation",
    "swarms",
    "lanes",
    "review",
    "gates",
    "handover",
    "completion",
)
CHAOS = (
    "kill_backend",
    "quit_restart",
    "crash_restart",
    "drop_notification",
    "timeout_subagent",
    "duplicate_event",
    "cancel_ui",
    "advance_clock",
)
MODES = ("success", "failure", "chaos")


@dataclass
class DevelopmentCoverageRegistry:
    """Tracks which stage and chaos cells the suite exercised."""

    hits: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    def record(self, stage: str, mode: str = "success") -> None:
        self.hits[stage].add(mode)
        self._persist()

    def _persist(self) -> None:
        path = os.environ.get("CLAIM_EFFECT_DEV_COVERAGE_PATH", "").strip()
        if not path:
            return
        payload = {key: sorted(values) for key, values in self.hits.items()}
        Path(path).write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    def load(self, path: str) -> None:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        for key, values in raw.items():
            self.hits[key].update(values)

    def missing_stages(self) -> list[str]:
        return [stage for stage in STAGES if not self.hits.get(stage)]

    def missing_chaos(self) -> list[str]:
        return [name for name in CHAOS if not self.hits.get(name)]

    def report_lines(self) -> list[str]:
        lines = ["stage | success | failure | chaos"]
        for stage in STAGES + CHAOS:
            seen = self.hits.get(stage, set())
            cells = ["yes" if mode in seen else "GAP" for mode in MODES]
            lines.append(f"{stage} | " + " | ".join(cells))
        return lines

    def as_text(self) -> str:
        return "\n".join(self.report_lines())


DEV_COVERAGE = DevelopmentCoverageRegistry()


def record_dev_coverage(stage: str, mode: str = "success") -> None:
    DEV_COVERAGE.record(stage, mode)
