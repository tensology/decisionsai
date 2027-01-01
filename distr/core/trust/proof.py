"""Proof-carrying completion (M2): every completion claim is bound to a re-checkable checker.

A ``*.proof.json`` bundle contains typed claims. ``verify_proof_bundle`` re-runs the
deterministic checker for each claim; anything that cannot be re-checked is reported as
**unproven** (never silently dropped), and ``render_completion_text`` renders unproven
claims visibly. Bundles are portable: they carry the root and all evidence needed by the
checkers (offline mode validates hashes/receipts/design/policy without executing tests).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


# ------------------------------------------------------------------ checkers


def _check_file_hash(evidence: dict[str, Any], root: Path, *, execute: bool) -> tuple[bool, list[str], str]:
    rel = str(evidence.get("path") or "")
    expected = str(evidence.get("sha256") or "")
    path = root / rel
    if not rel:
        return False, ["file_hash claim has no path"], "file_hash"
    if not path.is_file():
        return False, [f"file missing: {rel}"], "file_hash"
    actual = _sha256_file(path) or ""
    if not expected or actual != expected:
        return False, [f"file hash mismatch for {rel} (expected {expected[:12]}, got {actual[:12]})"], "file_hash"
    return True, [], "file_hash"


def _check_graph_citation(evidence: dict[str, Any], root: Path, *, execute: bool) -> tuple[bool, list[str], str]:
    from .verifier import verify_graph_citation

    citation = evidence.get("citation") if isinstance(evidence.get("citation"), dict) else evidence
    result = verify_graph_citation(citation, root=root)
    return bool(result.get("ok")), list(result.get("reasons") or []), "graph_citation"


def _run_command(command: list[str], root: Path, timeout: int = 120) -> tuple[int, str]:
    try:
        proc = subprocess.run(command, cwd=str(root), capture_output=True, text=True, timeout=timeout, check=False)
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return int(proc.returncode), output
    except Exception as exc:  # noqa: BLE001
        return 1, f"command error: {exc}"


def _check_test_run(evidence: dict[str, Any], root: Path, *, execute: bool) -> tuple[bool, list[str], str]:
    command = evidence.get("command")
    if isinstance(command, str):
        command = command.split()
    if not isinstance(command, list) or not command:
        return False, ["test_run claim has no command"], "test_run"
    expected_exit = int(evidence.get("expected_exit") or 0)
    claimed_passed = bool(evidence.get("passed"))
    if not execute:
        if not claimed_passed or expected_exit != 0:
            return False, ["offline verification cannot prove a failing/negative test claim"], "test_run"
        return True, [], "test_run"
    code, output = _run_command([str(c) for c in command], root)
    observed_sha = _sha256_text(output)
    evidence["observed_output_sha256"] = observed_sha
    evidence["observed_exit"] = code
    if code != expected_exit:
        return False, [f"test command exited {code}, claim expected {expected_exit}: {' '.join(map(str, command))}"], "test_run"
    if not claimed_passed:
        return False, ["test claim asserts a pass but expected_exit is non-zero"], "test_run"
    return True, [], "test_run"


def _check_receipt(evidence: dict[str, Any], root: Path, *, execute: bool) -> tuple[bool, list[str], str]:
    from .receipts import verify_chain_offline

    rows = evidence.get("receipts")
    if not isinstance(rows, list) or not rows:
        return False, ["receipt claim carries no receipt records"], "receipt"
    chain = verify_chain_offline(rows)
    reasons = list(chain.get("errors") or [])
    if not chain.get("ok"):
        return False, reasons or ["receipt chain invalid"], "receipt"
    return True, [], "receipt"


def _check_design_gate(evidence: dict[str, Any], root: Path, *, execute: bool) -> tuple[bool, list[str], str]:
    from distr.core.design.gate import evaluate_design_gate

    changed = str(evidence.get("changed_text") or "")
    design_md = str(evidence.get("design_md_path") or "")
    expected_sha = str(evidence.get("changed_text_sha256") or "")
    if not changed or not design_md:
        return False, ["design_gate claim needs changed_text and design_md_path"], "design_gate"
    if expected_sha and _sha256_text(changed) != expected_sha:
        return False, ["changed_text hash does not match the claim"], "design_gate"
    result = evaluate_design_gate(changed, design_md, project_root=root, changed_path=str(evidence.get("changed_path") or "changed-ui"),
                                  receipt=False)
    if not result.get("ok"):
        return False, list(result.get("reasons") or ["design gate rejected the change"]), "design_gate"
    return True, [], "design_gate"


def _check_policy_decision(evidence: dict[str, Any], root: Path, *, execute: bool) -> tuple[bool, list[str], str]:
    from distr.core.trust.policy_engine import evaluate, load_engine

    tool = str(evidence.get("tool") or "")
    if not tool:
        return False, ["policy_decision claim has no tool"], "policy_decision"
    engine = load_engine()
    result = evaluate(engine, tool, evidence.get("args") if isinstance(evidence.get("args"), dict) else {},
                      mode=str(evidence.get("mode") or "default"),
                      interactive=evidence.get("interactive",
                                               (evidence.get("mode") or "default") != "non-interactive"))
    claimed = str(evidence.get("decision") or "")
    if result["decision"] != claimed:
        return False, [f"policy now says {result['decision']!r}, claim said {claimed!r}"], "policy_decision"
    if claimed not in {"allow", "ask_user", "deny"}:
        return False, [f"unknown claimed decision {claimed!r}"], "policy_decision"
    return True, [], "policy_decision"


def _check_cross_model_review(evidence: dict[str, Any], root: Path, *, execute: bool) -> tuple[bool, list[str], str]:
    """VNX-inspired exact-commit cross-model second-opinion gate."""
    commit_sha = str(evidence.get("commit_sha") or "").strip()
    author_model = str(evidence.get("author_model") or "").strip().lower()
    if not commit_sha:
        return False, ["cross_model_review claim missing commit_sha"], "cross_model_review"
    if not author_model:
        return False, ["cross_model_review claim missing author_model"], "cross_model_review"

    raw_reviews = evidence.get("reviews")
    if isinstance(raw_reviews, list) and raw_reviews:
        reviews = [r for r in raw_reviews if isinstance(r, dict)]
    else:
        reviews = [{
            "reviewer_model": evidence.get("reviewer_model"),
            "verdict": evidence.get("verdict"),
        }]

    approved_models: set[str] = set()
    for rev in reviews:
        rmodel = str(rev.get("reviewer_model") or "").strip().lower()
        verdict = str(rev.get("verdict") or "").strip().lower()
        if not rmodel:
            return False, ["cross_model_review entry missing reviewer_model"], "cross_model_review"
        if rmodel == author_model:
            return False, [f"self-review forbidden: reviewer_model {rmodel!r} matches author_model"], "cross_model_review"
        if verdict != "approve":
            return False, [f"cross_model_review verdict from {rmodel!r} is {verdict!r}, expected 'approve'"], "cross_model_review"
        approved_models.add(rmodel)

    min_reviewers = 2 if bool(evidence.get("high_risk")) else 1
    if len(approved_models) < min_reviewers:
        return False, [
            f"high_risk cross_model_review requires {min_reviewers} distinct non-author models, got {len(approved_models)}"
        ], "cross_model_review"

    if execute:
        code, out = _run_command(["git", "rev-parse", "--verify", f"{commit_sha}^{{commit}}"], root)
        if code != 0:
            return False, [f"commit {commit_sha} not found in repository: {out}"], "cross_model_review"
        expected_diff_sha = str(evidence.get("diff_sha256") or "").strip()
        if expected_diff_sha:
            dcode, dout = _run_command(["git", "show", "--format=", "--patch", commit_sha], root)
            if dcode != 0:
                return False, [f"could not read patch for commit {commit_sha}"], "cross_model_review"
            actual_diff_sha = _sha256_text(dout)
            if actual_diff_sha != expected_diff_sha:
                return False, [
                    f"commit {commit_sha} diff hash mismatch (expected {expected_diff_sha[:12]}, got {actual_diff_sha[:12]})"
                ], "cross_model_review"
    return True, [], "cross_model_review"


CHECKERS: dict[str, Callable[[dict[str, Any], Path, bool], tuple[bool, list[str], str]]] = {
    "file_hash": lambda ev, root, execute: _check_file_hash(ev, root, execute=execute),
    "graph_citation": lambda ev, root, execute: _check_graph_citation(ev, root, execute=execute),
    "test_run": lambda ev, root, execute: _check_test_run(ev, root, execute=execute),
    "receipt": lambda ev, root, execute: _check_receipt(ev, root, execute=execute),
    "design_gate": lambda ev, root, execute: _check_design_gate(ev, root, execute=execute),
    "policy_decision": lambda ev, root, execute: _check_policy_decision(ev, root, execute=execute),
    "cross_model_review": lambda ev, root, execute: _check_cross_model_review(ev, root, execute=execute),
}


# ------------------------------------------------------------------ claim + bundle API


def claim(kind: str, statement: str, evidence: dict[str, Any], *, claim_id: str | None = None) -> dict[str, Any]:
    if kind not in CHECKERS:
        raise ValueError(f"unknown claim kind {kind!r}; available: {sorted(CHECKERS)}")
    return {
        "id": claim_id or f"c-{uuid.uuid4().hex[:10]}",
        "kind": kind,
        "statement": str(statement),
        "evidence": dict(evidence or {}),
        "checker": kind,
    }


def _bundle_hash(claims: list[dict[str, Any]]) -> str:
    return _sha256_text(_canonical(claims))


def _bundle_registry() -> Path:
    try:
        from .receipts import trust_root

        return trust_root() / "proof_bundles.jsonl"
    except Exception:
        return Path(__file__).resolve().parents[3] / ".decisions" / "proof_bundles.jsonl"


def build_proof_bundle(
    card_id: str,
    claims: list[dict[str, Any]],
    *,
    root: str | Path,
    work_item_id: str = "",
    out_dir: str | Path | None = None,
    register: bool = True,
) -> dict[str, Any]:
    """Seal claims into a portable proof bundle; optionally write ``<card>.proof.json`` and register."""
    if not claims:
        raise ValueError("a proof bundle needs at least one claim")
    base = Path(root).expanduser().resolve()
    bundle = {
        "schema": 1,
        "bundle_id": f"proof-{uuid.uuid4().hex[:12]}",
        "card_id": str(card_id),
        "work_item_id": str(work_item_id or ""),
        "created_at": _now(),
        "root": str(base),
        "claims": claims,
    }
    bundle["bundle_hash"] = _bundle_hash(claims)
    path = ""
    if out_dir is not None:
        directory = Path(out_dir)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{str(card_id).replace('/', '_')}.proof.json"
        target.write_text(json.dumps(bundle, indent=2, default=str) + "\n", encoding="utf-8")
        path = str(target)
    if register:
        reg = _bundle_registry()
        reg.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "card_id": bundle["card_id"],
            "bundle_id": bundle["bundle_id"],
            "bundle_path": path,
            "bundle_hash": bundle["bundle_hash"],
            "claims": len(claims),
            "kinds": sorted({c["kind"] for c in claims}),
            "created_at": bundle["created_at"],
        }
        with reg.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
    bundle["bundle_path"] = path
    return bundle


def render_completion_text(verification: dict[str, Any]) -> str:
    lines = ["Completion claims:"]
    for item in verification.get("claims") or []:
        mark = "VERIFIED" if item.get("verified") else "UNPROVEN"
        lines.append(f"- [{mark}] {item.get('statement')}")
        if not item.get("verified"):
            for reason in item.get("reasons") or []:
                lines.append(f"    reason: {reason}")
    unproven = verification.get("unproven") or []
    if unproven:
        lines.append(f"{len(unproven)} UNPROVEN claim(s) — do not present the task as complete until resolved.")
    elif verification.get("total"):
        lines.append("All claims verified by deterministic checkers.")
    return "\n".join(lines)


def verify_proof_bundle(
    bundle_or_path: str | Path | dict[str, Any],
    *,
    root: str | Path | None = None,
    execute: bool = True,
) -> dict[str, Any]:
    """Re-check every claim; unverifiable claims become ``unproven`` (never silently dropped)."""
    if isinstance(bundle_or_path, (str, Path)):
        path = Path(bundle_or_path)
        try:
            bundle = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "unproven": [], "claims": [], "total": 0,
                    "completion_text": f"proof bundle unreadable: {exc}", "invalid_bundle": str(exc)}
        bundle["bundle_path"] = str(path)
    else:
        bundle = json.loads(json.dumps(bundle_or_path))  # deep copy (checkers may annotate evidence)
    claims = bundle.get("claims") if isinstance(bundle.get("claims"), list) else []
    expected_hash = str(bundle.get("bundle_hash") or "")
    hash_ok = not expected_hash or expected_hash == _bundle_hash(claims)
    base = Path(root or bundle.get("root") or ".").expanduser().resolve()
    results: list[dict[str, Any]] = []
    unproven: list[str] = []
    if not hash_ok:
        for item in claims:
            unproven.append(str(item.get("id")))
            results.append({"id": str(item.get("id")), "kind": str(item.get("kind")),
                            "statement": str(item.get("statement")), "verified": False,
                            "checker": str(item.get("checker")),
                            "reasons": ["bundle hash mismatch (claims tampered with after sealing)"]})
    else:
        for item in claims:
            kind = str(item.get("kind") or item.get("checker") or "")
            checker = CHECKERS.get(kind)
            if checker is None:
                verified, reasons = False, [f"no deterministic checker for claim kind {kind!r}"]
            else:
                try:
                    verified, reasons, _name = checker(dict(item.get("evidence") or {}), base, execute=execute)
                except Exception as exc:  # noqa: BLE001
                    verified, reasons = False, [f"checker error: {exc}"]
            if not verified:
                unproven.append(str(item.get("id")))
            results.append({
                "id": str(item.get("id")),
                "kind": kind,
                "statement": str(item.get("statement")),
                "verified": bool(verified),
                "checker": kind,
                "reasons": list(reasons or []),
                "evidence": item.get("evidence") if verified else None,
            })
    verification = {
        "ok": bool(hash_ok and not unproven and claims),
        "bundle_hash_ok": hash_ok,
        "bundle_id": bundle.get("bundle_id"),
        "card_id": bundle.get("card_id"),
        "root": str(base),
        "total": len(claims),
        "verified": sum(1 for r in results if r["verified"]),
        "unproven": unproven,
        "claims": results,
    }
    verification["completion_text"] = render_completion_text(verification)
    return verification


def proof_coverage() -> dict[str, Any]:
    """Fraction of registered completed cards whose proof bundles verify (offline checkers)."""
    reg = _bundle_registry()
    if not reg.is_file():
        return {"cards": 0, "verified": 0, "coverage": None}
    latest: dict[str, dict[str, Any]] = {}
    for line in reg.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("card_id"):
            latest[str(row["card_id"])] = row
    verified = 0
    for row in latest.values():
        path = str(row.get("bundle_path") or "")
        if not path or not Path(path).is_file():
            continue
        result = verify_proof_bundle(path, execute=False)
        if result.get("ok"):
            verified += 1
    total = len(latest)
    return {"cards": total, "verified": verified,
            "coverage": round(verified / total, 4) if total else None}


# ------------------------------------------------------------------ workflow emitters


def proof_for_code_change(
    root: str | Path,
    card_id: str,
    *,
    symbol: str,
    files: list[str],
    test_command: list[str] | str,
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Code change proof: graph citation + changed file hashes + observed passing test run."""
    from .evidence import build_graph_citation

    base = Path(root).expanduser().resolve()
    citation = build_graph_citation(base, symbol)
    claims = [claim("graph_citation", f"`{symbol}` exists at the cited file:line",
                    {"citation": citation})]
    for rel in files:
        digest = _sha256_file(base / rel)
        if not digest:
            raise ValueError(f"changed file missing: {rel}")
        claims.append(claim("file_hash", f"`{rel}` is at the claimed content hash",
                            {"path": rel, "sha256": digest}))
    command = test_command.split() if isinstance(test_command, str) else [str(c) for c in test_command]
    code, output = _run_command(command, base)
    if code != 0:
        raise ValueError(f"cannot claim a passing test run: command exited {code}: {command}")
    claims.append(claim("test_run", f"tests pass: {' '.join(command)}",
                        {"command": command, "expected_exit": 0, "passed": True,
                         "output_sha256": _sha256_text(output)}))
    bundle = build_proof_bundle(card_id, claims, root=base, out_dir=out_dir)
    return bundle


def proof_for_ui_change(
    root: str | Path,
    card_id: str,
    *,
    changed_text: str,
    design_md_path: str | Path,
    changed_path: str = "changed-ui",
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """UI change proof: design gate recomputable claim + DESIGN.md content hash."""
    from distr.core.design.gate import evaluate_design_gate

    base = Path(root).expanduser().resolve()
    design_path = Path(design_md_path)
    if not design_path.is_absolute():
        design_path = base / design_path
    gate = evaluate_design_gate(changed_text, design_path, project_root=base, changed_path=changed_path, receipt=False)
    if not gate.get("ok"):
        raise ValueError("cannot claim a passing design gate: " + "; ".join(gate.get("reasons") or []))
    design_digest = _sha256_file(design_path)
    claims = [
        claim("design_gate", f"design gate passes for {changed_path}",
              {"changed_text": changed_text, "changed_text_sha256": _sha256_text(changed_text),
               "design_md_path": str(design_path), "changed_path": changed_path}),
        claim("file_hash", f"`{design_path.name}` is at the claimed content hash",
              {"path": str(design_path.relative_to(base)) if str(design_path).startswith(str(base)) else str(design_path),
               "sha256": design_digest or ""}),
    ]
    return build_proof_bundle(card_id, claims, root=base, out_dir=out_dir)


def proof_for_mutation(
    root: str | Path,
    card_id: str,
    *,
    tool: str,
    args: dict[str, Any] | None,
    mode: str,
    receipts: list[dict[str, Any]],
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Mutation proof: policy decision recomputation + embedded hash-chained receipts."""
    from .policy_engine import evaluate, load_engine

    base = Path(root).expanduser().resolve()
    result = evaluate(load_engine(), tool, args or {}, mode=mode,
                      interactive=(mode != "non-interactive"))
    claims = [
        claim("policy_decision", f"policy decision for {tool} in {mode} mode is {result['decision']}",
              {"tool": tool, "args": args or {}, "mode": mode,
               "interactive": mode != "non-interactive", "decision": result["decision"]}),
        claim("receipt", f"{len(receipts)} chained receipt(s) recorded for the mutation",
              {"receipts": receipts}),
    ]
    return build_proof_bundle(card_id, claims, root=base, out_dir=out_dir)
