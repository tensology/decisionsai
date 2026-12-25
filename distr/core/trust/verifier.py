"""Independent verification planner and runner for Development chunks.

The verifier derives runnable checks from the WorkItem/chunk contract and
project conventions, executes them itself in the project folder, checks scope
drift and test integrity, and returns typed evidence + a verdict. It never
trusts the worker's self-report as its own result.
"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .contract import path_allowed
from .evidence import build_evidence_item
from .provenance import capture_repo_state, diff_since

_COMMAND_RE = re.compile(
    r"^(?:pytest|python(?:\s+-m)?\s+pytest|npm\s+(?:test|run\s+\w+)|pnpm\s+test|yarn\s+test|"
    r"node\s+--check|ruff\s+check|flake8|mypy|tsc\b|go\s+test|cargo\s+test|make\s+test)\b"
)
_TEST_PATH_RE = re.compile(r"(?i)(?:^|/)(?:tests?|__tests__)(?:/|$)|(?:^|/)test_[^/]+$|(?:^|/)[^/]+_test\.\w+$|\.(?:test|spec)\.\w+$")
_TEST_DEF_RE = re.compile(r"\b(?:def\s+test_\w+|it\s*\(|test\s*\()")
_ASSERT_RE = re.compile(r"(?i)\b(?:assert\b|expect\s*\(|should\b)")
_SKIP_RE = re.compile(r"(?i)(?:pytest\.mark\.skip|pytest\.mark\.xfail|@unittest\.skip|\b(?:it|test|describe)\.skip\s*\(|\bxit\s*\()")
_PASS_RE = re.compile(r"(?i)\b(?:pass(?:ed|ing)?|ok|green|success(?:ful)?)\b")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean(value: Any, limit: int = 500) -> str:
    return " ".join(str(value or "").split())[:limit]


def verifier_enabled() -> bool:
    env = os.environ.get("DECISIONS_TRUST_VERIFIER", "").strip().lower()
    if env in {"1", "true", "yes", "on"}:
        return True
    if env in {"0", "false", "no", "off"}:
        return False
    try:
        from distr.core.trust.runtime_snapshot import settings_snapshot

        return bool(settings_snapshot().get("trust_verifier_enabled", True))
    except Exception:
        return True


def verifier_active() -> bool:
    """Independent verification is part of the Trust Kernel rollout (shadow/enforce)."""
    if not verifier_enabled():
        return False
    try:
        from .gate import trust_kernel_mode

        return trust_kernel_mode() != "off"
    except Exception:
        return False


def _required_claims(work_item: dict[str, Any], chunk: dict[str, Any]) -> list[str]:
    claims: list[str] = []
    for source in (
        work_item.get("acceptance") or [],
        chunk.get("evidence_required") or [],
        chunk.get("checks") or [],
    ):
        for item in source:
            text = _clean(item, 500)
            if text and text not in claims:
                claims.append(text)
    return claims


def _is_test_path(path: str) -> bool:
    return bool(_TEST_PATH_RE.search(str(path or "").replace("\\", "/")))


def _run_git(root: Path, args: list[str], timeout: float = 8.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True,
            timeout=timeout, check=False,
        )
        return proc.returncode, (proc.stdout or "")
    except Exception:
        return 1, ""


def resolve_project_root(work_item: dict[str, Any], chunk: dict[str, Any] | None = None) -> str:
    chunk = chunk if isinstance(chunk, dict) else {}
    for value in (chunk.get("project_root"), work_item.get("project_root"), work_item.get("project_folder")):
        if str(value or "").strip():
            return str(Path(str(value)).expanduser().resolve())
    project_id = work_item.get("project_id")
    if project_id is None:
        return ""
    try:
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as db:
            project = db.get(Project, int(project_id))
            folder = str(getattr(project, "folder_location", "") or "").strip()
        return str(Path(folder).expanduser().resolve()) if folder else ""
    except Exception:
        return ""


def _project_commands(project_root: Path) -> list[str]:
    commands: list[str] = []
    has_root_tests = any(project_root.glob("test_*.py")) or any(project_root.glob("*_test.py"))
    if has_root_tests or (project_root / "pytest.ini").is_file() or (project_root / "pyproject.toml").is_file() or (project_root / "tests").is_dir():
        commands.append("pytest -q")
    package = project_root / "package.json"
    if package.is_file():
        try:
            import json

            data = json.loads(package.read_text(encoding="utf-8"))
            scripts = data.get("scripts") if isinstance(data, dict) else {}
            if isinstance(scripts, dict) and scripts.get("test"):
                commands.append("npm test")
        except Exception:
            pass
    return commands


def build_verification_plan(
    work_item: dict[str, Any],
    chunk: dict[str, Any],
    *,
    project_root: str | Path | None = None,
) -> dict[str, Any]:
    """Derive an inspectable verification plan from contract fields + conventions."""
    work_item = work_item if isinstance(work_item, dict) else {}
    chunk = chunk if isinstance(chunk, dict) else {}
    root_text = str(project_root or resolve_project_root(work_item, chunk) or "").strip()
    root = Path(root_text).expanduser() if root_text else None
    commands: list[str] = []
    sources: list[str] = []
    for value in work_item.get("test_commands") or []:
        text = _clean(value, 1000).strip("`")
        if text and text not in commands:
            commands.append(text)
            sources.append("work_item.test_commands")
    for value in chunk.get("checks") or []:
        text = _clean(value, 1000).strip("`")
        if _COMMAND_RE.match(text) and text not in commands:
            commands.append(text)
            sources.append("chunk.checks")
    if not commands and root is not None and root.is_dir():
        for text in _project_commands(root):
            if text not in commands:
                commands.append(text)
                sources.append("project_convention")
    if not commands:
        # A verification dict on a chunk may carry a runnable check command.
        verification = chunk.get("result", {}).get("verification") if isinstance(chunk.get("result"), dict) else None
        if isinstance(verification, dict):
            for row in verification.get("checks") or []:
                if not isinstance(row, dict):
                    continue
                text = _clean(row.get("check"), 1000).strip("`")
                if _COMMAND_RE.match(text) and text not in commands:
                    commands.append(text)
                    sources.append("previous_verification")
    checks: list[dict[str, Any]] = []
    for index, command in enumerate(commands[:6], start=1):
        lowered = command.lower()
        if "pytest" in lowered or "test" in lowered or "go test" in lowered or "cargo test" in lowered:
            kind = "test"
        elif "ruff" in lowered or "flake8" in lowered or "lint" in lowered:
            kind = "lint"
        elif "mypy" in lowered or "tsc" in lowered:
            kind = "type"
        else:
            kind = "command"
        checks.append({
            "id": f"check-{index}",
            "kind": kind,
            "command": command,
            "source": sources[index - 1] if index - 1 < len(sources) else "contract",
            "required": True,
        })
    return {
        "schema": 1,
        "chunk_id": str(chunk.get("id") or ""),
        "project_root": str(root) if root is not None else "",
        "required": bool(reviewer_required(work_item, chunk)),
        "claims": _required_claims(work_item, chunk),
        "checks": checks,
        "test_integrity": {"ok": True, "defects": []},
    }


def reviewer_required(work_item: dict[str, Any], chunk: dict[str, Any]) -> bool:
    try:
        from distr.core.workflow.adversarial_review import reviewer_required as _required

        return bool(_required(work_item, chunk))
    except Exception:
        if "reviewer_required" in chunk:
            return bool(chunk.get("reviewer_required"))
        return str((chunk or {}).get("depth") or work_item.get("depth") or "").lower() == "deep" or str(
            (chunk or {}).get("risk") or work_item.get("risk") or ""
        ).lower() in {"high", "critical"}


def check_scope_drift(
    work_item: dict[str, Any],
    chunk: dict[str, Any],
    changed_paths: Iterable[Any] | None,
) -> dict[str, Any]:
    work_item = work_item if isinstance(work_item, dict) else {}
    chunk = chunk if isinstance(chunk, dict) else {}
    contract = work_item.get("trust_contract") if isinstance(work_item.get("trust_contract"), dict) else {}
    read_only = bool(
        contract.get("read_only") is True
        or work_item.get("read_only") is True
        or str(work_item.get("work_mode") or "").lower() == "audit"
        or str(work_item.get("autonomy_level") or work_item.get("autonomy") or "").lower() == "plan"
    )
    allowed = list(chunk.get("allowed_paths") or contract.get("allowed_write_paths") or [])
    if not allowed and not contract:
        allowed = list(work_item.get("affected_surfaces") or [])
    changed = [_clean(path, 500).replace("\\", "/").lstrip("./") for path in (changed_paths or []) if _clean(path, 500)]
    outside: list[str] = []
    defects: list[str] = []
    if read_only and changed:
        defects.append("read-only contract forbids changes: " + ", ".join(changed))
        outside = list(changed)
    elif allowed and changed:
        for path in changed:
            if not path_allowed(allowed, path):
                outside.append(path)
                defects.append(f"scope drift: changed path is outside allowed paths: {path}")
    if read_only and not changed:
        allowed = []
    return {
        "ok": not defects,
        "read_only": read_only,
        "allowed_paths": allowed,
        "changed_paths": changed,
        "outside_paths": outside,
        "defects": defects,
    }


def check_test_integrity(
    project_root: str | Path | None,
    changed_paths: Iterable[Any] | None,
) -> dict[str, Any]:
    root_text = str(project_root or "").strip()
    changed = [_clean(path, 500).replace("\\", "/") for path in (changed_paths or []) if _clean(path, 500)]
    test_paths = [path for path in changed if _is_test_path(path)]
    defects: list[str] = []
    deleted: list[str] = []
    weakened: list[str] = []
    if not test_paths:
        return {"ok": True, "changed_test_files": [], "deleted_tests": [], "weakened_tests": [], "defects": []}
    root = Path(root_text).expanduser() if root_text else None
    for path in test_paths:
        target = (root / path) if root is not None else None
        if target is not None and not target.exists():
            deleted.append(path)
            defects.append(f"test file deleted: {path}")
            continue
        if root is None or not root.is_dir():
            continue
        rc, diff = _run_git(root, ["diff", "--unified=0", "HEAD", "--", path])
        if rc != 0 or not diff:
            continue
        removed_defs = added_defs = removed_asserts = added_asserts = 0
        skip_added = False
        for line in diff.splitlines():
            if line.startswith(("+++", "---", "@@")):
                continue
            if line.startswith("-"):
                removed_defs += len(_TEST_DEF_RE.findall(line))
                removed_asserts += len(_ASSERT_RE.findall(line))
            elif line.startswith("+"):
                added_defs += len(_TEST_DEF_RE.findall(line))
                added_asserts += len(_ASSERT_RE.findall(line))
                if _SKIP_RE.search(line):
                    skip_added = True
        if removed_defs > added_defs:
            weakened.append(path)
            defects.append(f"tests removed or weakened in {path}")
        if removed_asserts > added_asserts:
            weakened.append(path)
            defects.append(f"assertions removed in {path}")
        if skip_added:
            weakened.append(path)
            defects.append(f"skipped/xfailed test added in {path}")
    weakened = list(dict.fromkeys(weakened))
    return {
        "ok": not defects,
        "changed_test_files": test_paths,
        "deleted_tests": deleted,
        "weakened_tests": weakened,
        "defects": list(dict.fromkeys(defects)),
    }


def _execution_command(command: str) -> str:
    """Use the running Decisions interpreter when the shell PATH lacks python/pytest."""
    try:
        parts = shlex.split(str(command or ""))
    except ValueError:
        return str(command or "")
    if not parts:
        return str(command or "")
    first = parts[0]
    if shutil.which(first):
        return str(command or "")
    executable = sys.executable
    if first in {"python", "python3"}:
        parts = [executable, *parts[1:]]
    elif first == "pytest":
        parts = [executable, "-m", "pytest", *parts[1:]]
    else:
        return str(command or "")
    return shlex.join(parts)


def _bounded(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else text[:limit] + "\n... (truncated)"


def run_independent_verification(
    work_item: dict[str, Any],
    chunk: dict[str, Any],
    *,
    project_root: str | Path | None = None,
    changed_paths: Iterable[Any] | None = None,
    timeout: int = 180,
    max_checks: int = 6,
) -> dict[str, Any]:
    """Run independent checks in the project root and return evidence + verdict."""
    work_item = work_item if isinstance(work_item, dict) else {}
    chunk = chunk if isinstance(chunk, dict) else {}
    root_text = str(project_root or resolve_project_root(work_item, chunk) or "").strip()
    required = reviewer_required(work_item, chunk)
    plan = build_verification_plan(work_item, chunk, project_root=root_text)
    scope = check_scope_drift(work_item, chunk, changed_paths)
    integrity = check_test_integrity(root_text, changed_paths)
    defects: list[str] = [*scope["defects"], *integrity["defects"]]
    checks_results: list[dict[str, Any]] = []
    evidence_items: list[dict[str, Any]] = []
    claims = list(plan.get("claims") or [])
    started = time.monotonic()
    root = Path(root_text).expanduser() if root_text else None
    if not root or not root.is_dir():
        if required:
            defects.append("independent verification requires an available project folder")
        status = "failed" if defects or required else "not_run"
        return {
            "schema": 1, "status": status, "passed": not defects and not required,
            "required": required, "plan": plan, "checks": [], "evidence": [],
            "scope_drift": scope, "test_integrity": integrity, "defects": list(dict.fromkeys(defects)),
            "verifier": "independent_verifier", "duration_ms": int((time.monotonic() - started) * 1000),
        }
    checks = plan.get("checks") or []
    if not checks and required:
        defects.append("no runnable independent verification command was determined from the contract")
    for check in checks[:max(1, int(max_checks))]:
        command = str(check.get("command") or "").strip()
        if not command:
            continue
        check_started = time.monotonic()
        exit_code = None
        output = ""
        passed = False
        timed_out = False
        try:
            proc = subprocess.run(
                _execution_command(command), shell=True, cwd=str(root), capture_output=True, text=True,
                timeout=max(1, int(timeout)), check=False,
            )
            exit_code = int(proc.returncode)
            output = _bounded((proc.stdout or "") + (proc.stderr or ""))
            passed = exit_code == 0
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            output = _bounded(str(getattr(exc, "stdout", "") or getattr(exc, "stderr", "") or ""))
            defects.append(f"independent check timed out: {command}")
        except Exception as exc:
            output = _bounded(str(exc))
            defects.append(f"independent check could not run: {command}: {exc}")
        duration_ms = int((time.monotonic() - check_started) * 1000)
        if not passed and exit_code is not None:
            defects.append(f"independent check failed (exit {exit_code}): {command}")
        check_row = {
            "id": check.get("id"), "kind": check.get("kind"), "command": command,
            "passed": passed, "exit_code": exit_code, "timed_out": timed_out,
            "duration_ms": duration_ms, "output_hash": hashlib.sha256(output.encode("utf-8")).hexdigest(),
            "output_preview": output[:500],
        }
        checks_results.append(check_row)
        for claim in (claims or [_clean(chunk.get("title") or chunk.get("goal") or "chunk verification", 500)]):
            evidence_items.append(build_evidence_item(
                claim=claim, kind=str(check.get("kind") or "check"), command=command,
                passed=passed, exit_code=exit_code, output=output,
                verifier="independent_verifier", captured=True,
                metadata={"check_id": check.get("id"), "source": check.get("source")},
            ))
    if not checks_results and not required and not defects:
        verification_status = "not_run"
        passed = True
    else:
        verification_status = "passed" if checks_results and all(row["passed"] for row in checks_results) and not defects else "failed"
        passed = verification_status == "passed" and not defects
    result = {
        "schema": 1,
        "status": "passed" if passed else "failed",
        "passed": passed,
        "required": required,
        "plan": plan,
        "checks": checks_results,
        "evidence": evidence_items,
        "verification": {
            "status": "passed" if passed else "failed",
            "checks": [
                {"check": row["command"], "status": "passed" if row["passed"] else "failed",
                 "exit_code": row["exit_code"], "output_hash": row["output_hash"]}
                for row in checks_results
            ],
            "verifier": "independent_verifier",
            "independent": True,
        },
        "scope_drift": scope,
        "test_integrity": integrity,
        "defects": list(dict.fromkeys(defects)),
        "verifier": "independent_verifier",
        "duration_ms": int((time.monotonic() - started) * 1000),
    }
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "independent_verification_completed",
            work_item_id=work_item.get("id"), chunk_id=chunk.get("id"),
            passed=bool(passed), checks=len(checks_results),
            defects=len(result["defects"]), duration_seconds=round((time.monotonic() - started), 3),
            risk=chunk.get("risk") or work_item.get("risk"),
            depth=chunk.get("depth") or work_item.get("depth"),
        )
    except Exception:
        pass
    return result


# ------------------------------------------------------------------ graph citation verification


def verify_graph_citation(citation: Any, *, root: str | Path | None = None) -> dict:
    """Verify a graph citation against the live file and the current graph index.

    Invalid when the file changed since the citation, the index was rebuilt (hash drift),
    the file is missing, or the cited symbol/line no longer matches the file content.
    """
    if not isinstance(citation, dict) or citation.get("kind") != "graph":
        return {"ok": False, "stale": False, "reasons": ["not a graph citation"]}
    reasons: list[str] = []
    stale = False
    workspace_root = Path(citation.get("workspace_root") or root or ".")
    path = workspace_root / str(citation.get("path") or "")
    symbol = str(citation.get("name") or citation.get("symbol") or "")
    if not path.is_file():
        return {"ok": False, "stale": True, "reasons": [f"cited file missing: {path}"]}
    try:
        current_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        return {"ok": False, "stale": True, "reasons": [f"cannot read cited file: {exc}"]}
    cited_sha = str(citation.get("file_sha256") or "")
    if not cited_sha or current_sha != cited_sha:
        stale = True
        reasons.append("file content changed since the citation (stale)")

    try:
        from distr.core.codegraph.store import GraphStore, workspace_key
        from distr.core.codegraph.subprojects import resolve_workspace

        base = resolve_workspace(workspace_root)
        ws = workspace_key(base)
        store = GraphStore()
        try:
            row = store.conn.execute(
                "SELECT sha256 FROM files WHERE workspace=? AND path=?",
                (ws, str(citation.get("path") or "")),
            ).fetchone()
            meta_hash = store.get_meta(ws, "index_hash")
        finally:
            store.close()
        if str(citation.get("workspace") or "") != ws:
            reasons.append("citation workspace key does not match the workspace root")
        if row is None:
            reasons.append("cited file is not in the current graph index")
        elif str(row["sha256"]) != cited_sha:
            stale = True
            reasons.append("graph index holds a different file hash than the citation")
        if meta_hash and str(citation.get("index_hash") or "") != meta_hash:
            stale = True
            reasons.append("graph index changed since the citation (index_hash drift)")
    except Exception as exc:  # noqa: BLE001 - verification must fail closed on errors
        reasons.append(f"graph store unavailable: {exc}")

    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        start = int(citation.get("line") or 0)
        end = int(citation.get("end_line") or start)
        if start < 1 or start > len(lines):
            reasons.append("cited line is outside the file")
        elif symbol and not any(symbol in lines[i - 1] for i in range(start, min(len(lines), end) + 1)):
            reasons.append("cited symbol name not found within the cited line span")
    except OSError:
        pass

    return {"ok": not reasons, "stale": stale, "reasons": reasons}


def verify_graph_citations(citations: Any, *, root: str | Path | None = None) -> dict:
    items = citations if isinstance(citations, list) else []
    results = [verify_graph_citation(c, root=root) for c in items]
    return {
        "ok": all(r["ok"] for r in results),
        "total": len(results),
        "invalid": [r for r in results if not r["ok"]],
        "results": results,
    }
