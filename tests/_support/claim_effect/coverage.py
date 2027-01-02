"""Per-capability coverage registry for the claim-versus-effect harness."""
from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from tests._support.claim_effect.capabilities import CAPABILITIES


MODES = ("success", "failure", "timeout", "partial", "wrong_artifact", "claim_mismatch", "metamorphic")


@dataclass
class CoverageRegistry:
    """Tracks which capability × mode × surface cells the suite exercised."""

    hits: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    def record(self, capability: str, mode: str, surface: str = "chat") -> None:
        self.hits[capability].add(f"{mode}:{surface}")
        self.hits[capability].add(mode)
        self._persist()

    def _persist(self) -> None:
        path = os.environ.get("CLAIM_EFFECT_COVERAGE_PATH", "").strip()
        if not path:
            return
        payload = {key: sorted(values) for key, values in self.hits.items()}
        Path(path).write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    def load(self, path: str) -> None:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        for key, values in raw.items():
            self.hits[key].update(values)

    def missing(self) -> list[str]:
        gaps: list[str] = []
        for cap in CAPABILITIES:
            seen = self.hits.get(cap.id, set())
            for mode in ("success", "failure"):
                if mode not in seen:
                    gaps.append(f"{cap.id}:{mode}")
        return gaps

    def report_lines(self) -> list[str]:
        lines = ["capability | success | failure | timeout | partial | wrong_artifact | claim_mismatch | metamorphic"]
        for cap in CAPABILITIES:
            seen = self.hits.get(cap.id, set())
            cells = ["yes" if mode in seen else "GAP" for mode in MODES]
            lines.append(f"{cap.id} | " + " | ".join(cells))
        return lines

    def as_text(self) -> str:
        return "\n".join(self.report_lines())


COVERAGE = CoverageRegistry()


def record_coverage(capability: str, mode: str, surface: str = "chat") -> None:
    COVERAGE.record(capability, mode, surface)


def required_success_failure_gaps(registry: CoverageRegistry | None = None) -> list[str]:
    return (registry or COVERAGE).missing()


def covered_capabilities(registry: CoverageRegistry | None = None) -> Iterable[str]:
    return (registry or COVERAGE).hits.keys()
