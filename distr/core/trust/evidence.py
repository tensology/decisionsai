"""Typed evidence capture for Trust Receipts.

Evidence is a captured observation tied to a claim and a command/check. A model
claim by itself is never passing evidence: ``captured=False`` forces
``passed=False`` and no output hash is produced.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Iterable

EVIDENCE_SCHEMA = 1
EVIDENCE_KINDS = frozenset({
    "test", "command", "check", "review", "diff", "file_edit", "ui", "deploy",
    "secret", "manual", "other",
})
PASSED_RESULTS = {"passed", "pass", "ok", "green", "verified", "success"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean(value: Any, limit: int = 1000) -> str:
    return " ".join(str(value or "").split())[:limit]


def _list(value: Any, limit: int = 60) -> list[str]:
    if value in (None, ""):
        return []
    raw = value if isinstance(value, (list, tuple, set)) else [value]
    out: list[str] = []
    for item in raw:
        text = _clean(item, 500)
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _hash_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def build_evidence_item(
    *,
    claim: str,
    kind: str = "check",
    command: str = "",
    passed: bool = False,
    exit_code: int | None = None,
    output: Any = "",
    cwd: str = "",
    verifier: str = "",
    artifacts: Iterable[Any] | None = None,
    captured: bool = True,
    captured_at: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one normalized EvidenceItem. Uncatured/model claims cannot pass."""
    clean_claim = _clean(claim, 500)
    if not clean_claim:
        raise ValueError("Evidence needs a claim.")
    clean_kind = _clean(kind or "check", 30).lower()
    if clean_kind not in EVIDENCE_KINDS:
        clean_kind = "other"
    output_text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False, sort_keys=True, default=str)
    is_captured = bool(captured)
    is_passed = bool(passed) and is_captured
    if exit_code is not None and int(exit_code) != 0:
        is_passed = False
    item = {
        "schema": EVIDENCE_SCHEMA,
        "id": "",
        "claim": clean_claim,
        "kind": clean_kind,
        "command": _clean(command, 1000),
        "cwd": _clean(cwd, 500),
        "exit_code": int(exit_code) if exit_code is not None else None,
        "output": output_text[:4000],
        "output_hash": _hash_text(output_text) if is_captured else "",
        "passed": is_passed,
        "captured": is_captured,
        "verifier": _clean(verifier or "unknown", 120),
        "artifacts": _list(artifacts),
        "captured_at": _clean(captured_at or _now_iso(), 40),
        "metadata": dict(metadata or {}) if isinstance(metadata, dict) else {},
    }
    item["id"] = "ev-" + hashlib.sha1(
        "\x1f".join(str(item.get(key) or "") for key in ("claim", "kind", "command", "output_hash", "captured_at")).encode("utf-8")
    ).hexdigest()[:16]
    return item


def is_passing_evidence(item: Any) -> bool:
    return bool(
        isinstance(item, dict)
        and item.get("captured") is True
        and item.get("passed") is True
        and str(item.get("claim") or "").strip()
        and str(item.get("output_hash") or "").strip()
    )


def evidence_from_verification(
    verification: dict[str, Any] | None,
    *,
    claims: Iterable[Any] | None,
    verifier: str = "verification",
    cwd: str = "",
) -> list[dict[str, Any]]:
    """Turn a captured verification receipt into one EvidenceItem per claim.

    Empty/not-run verification produces no evidence; it never fabricates a pass.
    """
    verification = verification if isinstance(verification, dict) else {}
    checks = verification.get("checks") if isinstance(verification.get("checks"), list) else []
    passed_checks = [
        _clean(row.get("check") or "", 500)
        for row in checks
        if isinstance(row, dict) and str(row.get("status") or "").lower() in PASSED_RESULTS and str(row.get("check") or "").strip()
    ]
    status = str(verification.get("status") or "").strip().lower()
    if status not in PASSED_RESULTS and not passed_checks:
        return []
    if any(str(row.get("status") or "").lower() in {"failed", "error"} for row in checks if isinstance(row, dict)):
        return []
    command = "; ".join(dict.fromkeys(passed_checks)) or "verification"
    output = json.dumps({"status": status, "checks": checks}, ensure_ascii=False, sort_keys=True, default=str)
    fail_name = _clean(verification.get("verifier") or verifier or "verification", 120)
    items: list[dict[str, Any]] = []
    for claim in claims or []:
        clean = _clean(claim, 500)
        if not clean:
            continue
        items.append(build_evidence_item(
            claim=clean,
            kind="check",
            command=command,
            passed=True,
            exit_code=0,
            output=output,
            cwd=cwd,
            verifier=fail_name,
            captured=True,
            metadata={"verification_status": status, "checks": checks},
        ))
    return items


def evidence_from_state(states: Iterable[dict[str, Any]] | None, *, verifier: str = "workspace_state") -> list[dict[str, Any]]:
    """Normalize already-recorded typed workspace evidence entries."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for state in states or []:
        if not isinstance(state, dict):
            continue
        for entry in state.get("evidence") or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("result") or "").strip().lower() not in PASSED_RESULTS:
                continue
            claim = _clean(entry.get("claim"), 500)
            if not claim:
                continue
            command = _clean(entry.get("command"), 1000)
            output = json.dumps(
                {"result": entry.get("result"), "command": command, "commit": entry.get("commit") or ""},
                ensure_ascii=False, sort_keys=True, default=str,
            )
            item = build_evidence_item(
                claim=claim,
                kind="check",
                command=command,
                passed=True,
                exit_code=0,
                output=output,
                verifier=verifier,
                artifacts=entry.get("artifacts") or [],
                captured=True,
                captured_at=entry.get("verified_at") or None,
                metadata={"workspace_evidence_id": entry.get("id") or ""},
            )
            if item["id"] not in seen:
                seen.add(item["id"])
                items.append(item)
    return items


def acceptance_coverage(acceptance: Iterable[Any] | None, evidence_items: Iterable[dict[str, Any]] | None) -> dict[str, Any]:
    """Map each required acceptance claim to passing captured evidence."""
    required = [_clean(item, 500) for item in (acceptance or []) if _clean(item, 500)]
    passing = [item for item in (evidence_items or []) if is_passing_evidence(item)]
    by_claim: dict[str, list[str]] = {}
    for item in passing:
        claim = _clean(item.get("claim"), 500).casefold()
        by_claim.setdefault(claim, []).append(str(item.get("id") or ""))
    covered: list[str] = []
    missing: list[str] = []
    for claim in required:
        if by_claim.get(claim.casefold()):
            covered.append(claim)
        else:
            missing.append(claim)
    return {
        "ok": not missing,
        "required": required,
        "covered": covered,
        "missing": missing,
        "evidence_ids": [str(item.get("id") or "") for item in passing if item.get("id")],
        "passing_count": len(passing),
    }


def evidence_summary(evidence_items: Iterable[dict[str, Any]] | None) -> dict[str, Any]:
    items = [item for item in (evidence_items or []) if isinstance(item, dict)]
    passing = [item for item in items if is_passing_evidence(item)]
    return {
        "total": len(items),
        "passing": len(passing),
        "failed": sum(1 for item in items if not item.get("passed")),
        "uncaptured": sum(1 for item in items if not item.get("captured")),
        "kinds": sorted({str(item.get("kind") or "other") for item in items}),
        "verifiers": sorted({str(item.get("verifier") or "") for item in items if item.get("verifier")}),
    }


# ------------------------------------------------------------------ graph citations


def build_graph_citation(root, symbol: str) -> dict:
    """Build a verifiable citation for a symbol resolved from the code graph.

    A citation binds the graph index hash + the file content hash at citation time
    so ``verify_graph_citation`` can detect edits made after the citation.
    """
    from distr.core.codegraph.query import node as graph_node
    from distr.core.codegraph.subprojects import resolve_workspace

    base = resolve_workspace(root)
    data = graph_node(base, symbol)
    if "error" in data:
        raise ValueError(f"cannot cite symbol {symbol!r}: {data.get('error')}")
    sym = data["symbol"]
    meta = data["workspace"]
    source_file = (data.get("source") or [{}])[0]
    return {
        "kind": "graph",
        "workspace": meta["key"],
        "workspace_root": str(base),
        "path": sym["path"],
        "symbol": sym["qualified_name"],
        "name": sym["name"],
        "line": int(sym["start_line"]),
        "end_line": int(sym["end_line"]),
        "index_hash": meta["index_hash"],
        "file_sha256": source_file.get("sha256") or "",
    }
