"""Editable harness component tree (Harness²-inspired, adapted to DecisionsAI).

Eight components (c1..c8) around the model: system_prompt, guardrails, memory, tool_guidance,
subagents, skills, scripts, plugins. A Tree is a dict of component name -> text/JSON value.
Components are validated, diffable, sealable (fingerprint) and must not carry benchmark
verdicts (see contamination.py).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

COMPONENTS = (
    "system_prompt",
    "guardrails",
    "memory",
    "tool_guidance",
    "subagents",
    "skills",
    "scripts",
    "plugins",
)

# Reserved script basenames that proposals may never overwrite/shadow in factory edits.
RESERVED_SCRIPTS = frozenset({"run_evals.py", "judge.py"})

DEFAULT_TREE: dict[str, Any] = {
    "system_prompt": {"text": "Route tasks to the right skills and use the code graph before grep."},
    "guardrails": {"policy": "propose_confirm", "deny_destructive": True, "proof_check": False},
    "memory": {"context_index": True, "judgment_local": True},
    "tool_guidance": {"router_engine": "keyword", "normalize_queries": False, "budget_bytes": 8192,
                      "graph_first": False, "design_gate": False},
    "subagents": {"max_parallel": 1},
    "skills": {"native_precedence": True, "negative_triggers": True},
    "scripts": {},
    "plugins": {"middleware": ["call_integrity", "reflect_retry", "redact_secrets",
                             "context_filter", "clip_output", "record_receipt"]},
}

Tree = dict[str, Any]


def _flatten(tree: Tree, prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    for key in sorted(tree):
        value = tree[key]
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            out.update(_flatten(value, prefix=f"{name}."))
        else:
            out[name] = json.dumps(value, sort_keys=True, default=str)
    return out


def validate(tree: Tree, *, allow_subagents: bool = True,
             reserved_scripts: frozenset[str] | set[str] = frozenset()) -> None:
    if not isinstance(tree, dict):
        raise ValueError("harness tree must be a mapping of components")
    unknown = sorted(set(tree) - set(COMPONENTS))
    if unknown:
        raise ValueError(f"unknown harness component(s): {unknown}; expected {list(COMPONENTS)}")
    missing = sorted(set(COMPONENTS) - set(tree))
    if missing:
        raise ValueError(f"missing harness component(s): {missing}")
    if not allow_subagents and int((tree.get("subagents") or {}).get("max_parallel", 1)) > 1:
        raise ValueError("subagents disabled: max_parallel must be 1")
    scripts = tree.get("scripts") or {}
    if not isinstance(scripts, dict):
        raise ValueError("scripts component must be a mapping of basename -> content")
    for name in scripts:
        if not isinstance(name, str) or "/" in name or not name.endswith(".py"):
            raise ValueError(f"script entries must be bare .py basenames, got {name!r}")
        if name in set(reserved_scripts) | set(RESERVED_SCRIPTS):
            raise ValueError(f"script {name!r} is reserved and cannot be edited")


def fingerprint(tree: Tree) -> str:
    payload = json.dumps(_flatten(tree), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha1(payload).hexdigest()[:16]


def diff_summary(new: Tree, old: Tree) -> dict[str, list[str]]:
    a, b = _flatten(old), _flatten(new)
    added = sorted(k for k in b if k not in a)
    removed = sorted(k for k in a if k not in b)
    modified = sorted(k for k in a if k in b and a[k] != b[k])
    return {"added": added, "removed": removed, "modified": modified}


def apply_edits(tree: Tree, edits: dict[str, Any]) -> Tree:
    """Return a deep-ish copy with dotted-path edits applied (``tool_guidance.router_engine``)."""
    import copy

    out = copy.deepcopy(tree)
    for path, value in edits.items():
        parts = path.split(".")
        cur: Any = out
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
            if not isinstance(cur, dict):
                raise ValueError(f"cannot edit through non-mapping at {path!r}")
        cur[parts[-1]] = value
    return out


def write_tree(tree: Tree, root: str | Path) -> Path:
    dest = Path(root)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "harness.json").write_text(json.dumps(tree, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return dest


def read_tree(root: str | Path) -> Tree:
    path = Path(root) / "harness.json"
    return json.loads(path.read_text(encoding="utf-8"))
