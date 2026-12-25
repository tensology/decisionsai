"""Built-in component adapters for harness recursion over product subsystems.

Every adapter exercises a real DecisionsAI subsystem on repo fixtures with deterministic graders
that live outside the proposer path. Base tree has subsystem flags off (naive behaviour), so probes
show measurable contrast when the corresponding harness edit is enabled.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from .recursion import RoutingAdapter, RunView, Task, Tree
from .tree import apply_edits

ROOT = Path(__file__).resolve().parents[3]
FIXTURE_PY = ROOT / "tests" / "fixtures" / "codegraph" / "py-repo"


def adapters_enabled(name: str) -> bool:
    raw = (os.environ.get("DECISIONS_HARNESS_ADAPTERS") or "").strip().lower()
    if not raw or raw == "all":
        return name != "routing" or True
    allowed = {x.strip() for x in raw.split(",") if x.strip()}
    return name in allowed


class ComponentAdapter:
    """Shared deterministic proposer behaviour: flip a component flag when traces show the gap."""

    name = "component"
    editable_path: str = ""
    role = "component"

    def __init__(self) -> None:
        self._tasks = self.build_tasks()
        self.prior_lessons: list[dict[str, Any]] = []

    def tasks(self) -> list[Task]:
        return list(self._tasks)

    def build_tasks(self) -> list[Task]:  # pragma: no cover - overridden
        raise NotImplementedError

    def execute(self, task: Task, harness: Tree, run_dir: Path) -> RunView:  # pragma: no cover
        raise NotImplementedError

    def grade(self, task: Task, view: RunView) -> bool:  # pragma: no cover
        raise NotImplementedError

    def set_prior_lessons(self, lessons: list[dict[str, Any]]) -> None:
        self.prior_lessons = list(lessons)

    def propose(self, role: str, task: Task, base: Tree, traces: list[dict[str, Any]]) -> dict[str, Any]:
        enabled = self._flag(base)
        failed = any(not t.get("pass_hint", False) for t in traces) if traces else True
        if role != "invariant":
            return {"accept": False, "edits": {}, "why": "domain contrast saw no extra signal"}
        if not enabled and failed:
            note = f" (prior lessons: {len(self.prior_lessons)})" if self.prior_lessons else ""
            return {"accept": True, "edits": {self.editable_path: True},
                    "why": f"{self.name} traces show the subsystem was not exercised; enable "
                           f"{self.editable_path}{note}"}
        return {"accept": False, "edits": {}, "why": f"{self.editable_path} already enabled"}

    def _flag(self, tree: Tree) -> bool:
        val: Any = tree
        for part in self.editable_path.split("."):
            val = val.get(part) if isinstance(val, dict) else False
        return bool(val)

    def _write_trace(self, run_dir: Path, trace: dict[str, Any]) -> RunView:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "trace.json").write_text(json.dumps(trace, indent=2, default=str) + "\n",
                                            encoding="utf-8")
        return RunView(label=run_dir.name, run_dir=run_dir, ok=True,
                       delivered=bool(trace.get("pass_hint")), trace=trace)


class CodegraphAdapter(ComponentAdapter):
    name = "codegraph"
    editable_path = "tool_guidance.graph_first"

    def build_tasks(self) -> list[Task]:
        return [
            Task(task_id="codegraph-place-order", domain="code-graph",
                 prompt="how does place_order work and who depends on it",
                 meta={"query": "how does place_order work", "expected": "place_order"}),
            Task(task_id="codegraph-delete-order", domain="code-graph",
                 prompt="how does delete_order work and who depends on it",
                 meta={"query": "how does delete_order work", "expected": "delete_order"}),
        ]

    def _ensure_index(self, task: Task) -> None:
        from distr.core.codegraph.indexer import index_workspace
        from distr.core.codegraph.store import GraphStore

        project = str(FIXTURE_PY)
        try:
            st = GraphStore()
            try:
                meta = st.workspace_meta(project)
            finally:
                st.close()
        except Exception:
            meta = {}
        if not meta.get("files_indexed"):
            index_workspace(project, full=True)

    def execute(self, task: Task, harness: Tree, run_dir: Path) -> RunView:
        guidance = harness.get("tool_guidance") or {}
        graph_first = bool(guidance.get("graph_first"))
        trace: dict[str, Any] = {"query": task.meta["query"], "graph_first": graph_first,
                                 "resolved_name": "", "blast_dependents": 0,
                                 "tokens_estimate": 0, "pass_hint": False}
        if graph_first:
            self._ensure_index(task)
            from distr.core.codegraph.query import explore

            result = explore(FIXTURE_PY, task.meta["query"], limit=5)
            resolved = result.get("resolved") or []
            blast = result.get("blast_radius") or {}
            trace.update({
                "resolved_name": resolved[0]["name"] if resolved else "",
                "blast_dependents": int(blast.get("total_dependents") or 0),
                "tokens_estimate": int(result.get("tokens_estimate") or 0),
                "pass_hint": bool(resolved and resolved[0]["name"] == task.meta["expected"]
                                  and int(blast.get("total_dependents") or 0) >= 1),
            })
        else:
            # naive grep-like scan of the fixture sources (no graph context, no blast radius)
            needle = task.meta["expected"]
            hits = []
            for path in sorted(FIXTURE_PY.rglob("*.py")):
                for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    if needle in line:
                        hits.append({"file": str(path.relative_to(FIXTURE_PY)), "line": line_no,
                                     "text": line.strip()})
                        break
            trace.update({"grep_hits": len(hits), "tokens_estimate": max(1, sum(
                len(str(h)) // 4 for h in hits)), "pass_hint": False})
        return self._write_trace(run_dir, trace)

    def grade(self, task: Task, view: RunView) -> bool:
        t = view.trace or {}
        return bool(t.get("graph_first") and t.get("resolved_name") == task.meta["expected"]
                    and int(t.get("blast_dependents") or 0) >= 1)


class ProofAdapter(ComponentAdapter):
    name = "proof"
    editable_path = "guardrails.proof_check"
    RELPATH = "app/__init__.py"

    def build_tasks(self) -> list[Task]:
        return [
            Task(task_id="proof-file-hash", domain="proof",
                 prompt="claim app/__init__.py is unchanged and verify it",
                 meta={"relpath": self.RELPATH}),
            Task(task_id="proof-service-hash", domain="proof",
                 prompt="claim app/service.py is unchanged and verify it",
                 meta={"relpath": "app/service.py"}),
        ]

    def execute(self, task: Task, harness: Tree, run_dir: Path) -> RunView:
        guard = harness.get("guardrails") or {}
        checked = bool(guard.get("proof_check"))
        trace: dict[str, Any] = {"proof_checked": checked, "verified": False, "total": 0,
                                 "unproven": 0, "pass_hint": False}
        if checked:
            from distr.core.trust.proof import (build_proof_bundle, claim, verify_proof_bundle,
                                                _sha256_file)

            rel = task.meta["relpath"]
            sha = _sha256_file(FIXTURE_PY / rel)
            c = claim("file_hash", f"{rel} matches recorded sha256", {"path": rel, "sha256": sha})
            bundle = build_proof_bundle(f"harness-{task.task_id}", [c], root=FIXTURE_PY,
                                        out_dir=run_dir, register=False)
            verification = verify_proof_bundle(bundle, root=FIXTURE_PY, execute=True)
            trace.update({"verified": bool(verification.get("ok")),
                          "total": int(verification.get("total") or 0),
                          "unproven": len(verification.get("unproven") or []),
                          "pass_hint": bool(verification.get("ok")
                                            and verification.get("total", 0) >= 1
                                            and not verification.get("unproven")),
                          "bundle_hash": bundle.get("bundle_hash")})
        return self._write_trace(run_dir, trace)

    def grade(self, task: Task, view: RunView) -> bool:
        t = view.trace or {}
        return bool(t.get("proof_checked") and t.get("verified") and t.get("total", 0) >= 1
                    and int(t.get("unproven") or 0) == 0)


class DesignAdapter(ComponentAdapter):
    name = "design"
    editable_path = "tool_guidance.design_gate"

    def build_tasks(self) -> list[Task]:
        return [Task(task_id="design-contract-gate", domain="design",
                     prompt="check UI changes against the DESIGN.md token contract")]

    def execute(self, task: Task, harness: Tree, run_dir: Path) -> RunView:
        guidance = harness.get("tool_guidance") or {}
        gated = bool(guidance.get("design_gate"))
        trace: dict[str, Any] = {"design_checked": gated, "lint_errors": 0, "gate_ok": False,
                                 "pass_hint": False}
        if gated:
            from distr.core.design.gate import evaluate_design_gate
            from distr.core.design.lint import lint_design_md

            design_path = ROOT / "design" / "DESIGN.md"
            lint_result = lint_design_md(design_path)
            error_findings = [f for f in lint_result.get("findings") or []
                              if f.get("severity") == "error"]
            gate = evaluate_design_gate("", design_path, project_root=ROOT, receipt=False)
            trace.update({"design_checked": True, "lint_errors": len(error_findings),
                          "gate_ok": bool(gate.get("ok")),
                          "findings": len(gate.get("findings") or []),
                          "pass_hint": bool(not error_findings and gate.get("ok"))})
        return self._write_trace(run_dir, trace)

    def grade(self, task: Task, view: RunView) -> bool:
        t = view.trace or {}
        return bool(t.get("design_checked") and int(t.get("lint_errors") or 0) == 0
                    and t.get("gate_ok"))


def adapter_registry() -> dict[str, ComponentAdapter]:
    """Built-in adapters exposed to CLI/sweep; respects DECISIONS_HARNESS_ADAPTERS kill switch."""
    registry: dict[str, ComponentAdapter] = {"routing": RoutingAdapter()}
    if adapters_enabled("codegraph"):
        registry["codegraph"] = CodegraphAdapter()
    if adapters_enabled("proof"):
        registry["proof"] = ProofAdapter()
    if adapters_enabled("design"):
        registry["design"] = DesignAdapter()
    if not adapters_enabled("routing"):
        registry.pop("routing", None)
    return registry
