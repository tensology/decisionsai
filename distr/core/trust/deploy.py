"""Reversible production deploy plane for Trust Kernel.

Every production change is a plan with a commit/target, optional migrations,
canary/health check and an explicit rollback command. The deploy capability is
required; failed health/canary or migration steps trigger the rollback path and
both outcomes are recorded as captured evidence with a signed receipt.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .capabilities import CapabilityDenied, require_capability
from .context import get_current_capability_token
from .evidence import build_evidence_item


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean(value: Any, limit: int = 2000) -> str:
    return str(value or "").strip()[:limit]


def build_deploy_plan(
    *,
    target: str,
    command: str,
    commit: str = "",
    rollback_command: str = "",
    health_check: str = "",
    canary_command: str = "",
    migrations: list[dict[str, Any]] | None = None,
    backup_ref: str = "",
    production: bool = True,
    environment: str = "production",
    project_id: int | None = None,
    thread_id: int | None = None,
    irreversible_approved: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a validated deploy plan; production plans need rollback authority."""
    target = _clean(target, 200)
    command = _clean(command, 4000)
    if not target:
        raise ValueError("A deploy plan needs a target.")
    if not command:
        raise ValueError("A deploy plan needs a deploy command.")
    rollback = _clean(rollback_command, 4000)
    if production and not rollback and not irreversible_approved:
        raise ValueError("A production deploy plan needs a rollback command (or explicit irreversible approval).")
    migration_rows: list[dict[str, Any]] = []
    for index, row in enumerate(migrations or []):
        if not isinstance(row, dict):
            raise ValueError(f"Migration #{index + 1} must be an object.")
        step_command = _clean(row.get("command"), 4000)
        step_rollback = _clean(row.get("rollback_command"), 4000)
        if not step_command:
            raise ValueError(f"Migration #{index + 1} needs a command.")
        if production and not step_rollback:
            raise ValueError(f"Migration #{index + 1} needs a rollback_command before production use.")
        migration_rows.append({
            "id": _clean(row.get("id") or f"migration-{index + 1}", 120),
            "command": step_command,
            "rollback_command": step_rollback,
            "dry_run_command": _clean(row.get("dry_run_command"), 4000),
        })
    plan = {
        "schema": 1,
        "created_at": _now_iso(),
        "target": target,
        "environment": _clean(environment, 60) or "production",
        "production": bool(production),
        "commit": _clean(commit, 80),
        "command": command,
        "rollback_command": rollback,
        "health_check": _clean(health_check, 4000),
        "canary_command": _clean(canary_command, 4000),
        "migrations": migration_rows,
        "backup_ref": _clean(backup_ref, 200),
        "project_id": int(project_id) if project_id is not None else None,
        "thread_id": int(thread_id) if thread_id is not None else None,
        "irreversible_approved": bool(irreversible_approved),
        "extra": dict(extra or {}) if isinstance(extra, dict) else {},
    }
    errors = validate_deploy_plan(plan)
    if errors:
        raise ValueError("; ".join(errors))
    plan["plan_hash"] = hashlib.sha256(
        "|".join(str(plan.get(key) or "") for key in ("target", "command", "rollback_command", "commit", "health_check")).encode("utf-8")
    ).hexdigest()[:24]
    return plan


def validate_deploy_plan(plan: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(plan, dict):
        return ["A deploy plan object is required."]
    if not _clean(plan.get("target"), 200):
        errors.append("Deploy plan target is required.")
    if not _clean(plan.get("command"), 4000):
        errors.append("Deploy plan command is required.")
    production = bool(plan.get("production", True))
    if production and not _clean(plan.get("rollback_command"), 4000) and not plan.get("irreversible_approved"):
        errors.append("Production deploy requires a rollback command or explicit irreversible approval.")
    for index, row in enumerate(plan.get("migrations") or []):
        if not isinstance(row, dict) or not _clean(row.get("command"), 4000):
            errors.append(f"Migration #{index + 1} is missing a command.")
        elif production and not _clean(row.get("rollback_command"), 4000):
            errors.append(f"Migration #{index + 1} is missing a rollback command.")
    if _clean(plan.get("canary_command")) and not _clean(plan.get("rollback_command")) and production:
        errors.append("A canary deploy requires a rollback command.")
    return errors


def _run_default(command: str, *, cwd: str | None = None, timeout: int = 300) -> tuple[int, str]:
    proc = subprocess.run(
        str(command), shell=True, cwd=cwd or None, capture_output=True, text=True,
        timeout=max(1, int(timeout)), check=False,
    )
    return int(proc.returncode), (proc.stdout or "") + (proc.stderr or "")


def _normalize_run_result(raw: Any) -> tuple[int, str]:
    if isinstance(raw, tuple) and len(raw) >= 2:
        return int(raw[0]), str(raw[1] or "")
    if isinstance(raw, dict):
        return int(raw.get("exit_code", raw.get("returncode", 1))), str(raw.get("output", raw.get("stdout", "")) or "")
    if hasattr(raw, "returncode"):
        return int(getattr(raw, "returncode", 1)), str(getattr(raw, "stdout", "") or "") + str(getattr(raw, "stderr", "") or "")
    return int(raw) if isinstance(raw, (int, bool)) else 1, ""


def _evidence(claim: str, command: str, exit_code: int, output: str, *, kind: str = "deploy", passed: bool) -> dict[str, Any]:
    return build_evidence_item(
        claim=claim, kind=kind, command=command, passed=passed, exit_code=exit_code,
        output=output, verifier="deploy_runner", captured=True,
    )


def rollback_deploy(
    plan: dict[str, Any],
    *,
    runner: Callable[[str], Any] | None = None,
    timeout: int = 300,
    cwd: str | None = None,
) -> dict[str, Any]:
    errors = validate_deploy_plan(plan)
    if errors:
        raise ValueError("; ".join(errors))
    run = runner or (lambda command: _run_default(command, cwd=cwd, timeout=timeout))
    rollback_command = _clean(plan.get("rollback_command"))
    steps: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    if rollback_command:
        code, output = _normalize_run_result(run(rollback_command))
        steps.append({"step": "rollback", "command": rollback_command, "exit_code": code, "ok": code == 0})
        evidence.append(_evidence(
            f"deploy rollback {plan.get('target')}", rollback_command, code, output,
            kind="deploy", passed=code == 0,
        ))
    for migration in reversed(plan.get("migrations") or []):
        command = _clean(migration.get("rollback_command"))
        if not command:
            continue
        code, output = _normalize_run_result(run(command))
        steps.append({"step": f"{migration.get('id')}:rollback", "command": command, "exit_code": code, "ok": code == 0})
        evidence.append(_evidence(
            f"migration rollback {migration.get('id')}", command, code, output,
            kind="deploy", passed=code == 0,
        ))
    ok = all(step.get("ok") for step in steps) if steps else False
    return {
        "status": "rolled_back" if ok else "rollback_failed",
        "rollback_executed": bool(steps),
        "ok": ok,
        "steps": steps,
        "evidence": evidence,
    }


def execute_deploy(
    plan: dict[str, Any],
    *,
    token: Any = None,
    approved: bool = False,
    runner: Callable[[str], Any] | None = None,
    health_runner: Callable[[str], Any] | None = None,
    timeout: int = 300,
    cwd: str | None = None,
    dry_run: bool = False,
    confirmation_token: str | None = None,
    confirmation_session: str | None = None,
) -> dict[str, Any]:
    """Execute a deploy plan with capability check, health gate and auto-rollback."""
    errors = validate_deploy_plan(plan)
    if errors:
        raise ValueError("; ".join(errors))
    if not dry_run:
        from .mutations import guard_deploy_commit

        guard_deploy_commit(plan, confirmation_token=confirmation_token, session_id=confirmation_session)
    active_token = token if token is not None else get_current_capability_token()
    if not dry_run:
        require_capability(active_token, "deploy", approved=approved)
    run = runner or (lambda command: _run_default(command, cwd=cwd, timeout=timeout))
    check_run = health_runner or run
    started = time.monotonic()
    steps: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    rollback_result: dict[str, Any] | None = None

    def record_step(name: str, command: str, code: int, output: str, *, claim: str, kind: str = "deploy") -> None:
        steps.append({"step": name, "command": command, "exit_code": code, "ok": code == 0})
        evidence.append(_evidence(claim, command, code, output, kind=kind, passed=code == 0))

    if dry_run:
        dry_steps = []
        for migration in plan.get("migrations") or []:
            command = _clean(migration.get("dry_run_command") or migration.get("command"))
            if command:
                code, output = _normalize_run_result(run(command))
                record_step(f"{migration.get('id')}:dry_run", command, code, output, claim=f"migration dry run {migration.get('id')}")
                if code != 0:
                    break
        dry_steps.append("migrations")
        return {
            "status": "dry_run_failed" if any(not step["ok"] for step in steps) else "dry_run",
            "dry_run": True, "ok": not any(not step["ok"] for step in steps),
            "target": plan.get("target"), "steps": steps, "evidence": evidence,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }

    # Migration pre-steps (run rollback commands on failure).
    for migration in plan.get("migrations") or []:
        command = _clean(migration.get("command"))
        code, output = _normalize_run_result(run(command))
        record_step(f"{migration.get('id')}:apply", command, code, output, claim=f"migration {migration.get('id')} applied")
        if code != 0:
            rollback_result = rollback_deploy(plan, runner=run, timeout=timeout, cwd=cwd)
            break
    if rollback_result is None:
        if plan.get("backup_ref") and not plan.get("migrations"):
            pass
        command = _clean(plan.get("command"))
        code, output = _normalize_run_result(run(command))
        record_step("deploy", command, code, output, claim=f"deploy {plan.get('target')} completed")
        if code != 0:
            rollback_result = rollback_deploy(plan, runner=run, timeout=timeout, cwd=cwd)
        else:
            if _clean(plan.get("canary_command")):
                canary_command = _clean(plan.get("canary_command"))
                ccode, cout = _normalize_run_result(check_run(canary_command))
                record_step("canary", canary_command, ccode, cout, claim=f"deploy canary {plan.get('target')}", kind="deploy")
                if ccode != 0:
                    rollback_result = rollback_deploy(plan, runner=run, timeout=timeout, cwd=cwd)
            if rollback_result is None and _clean(plan.get("health_check")):
                health_command = _clean(plan.get("health_check"))
                hcode, hout = _normalize_run_result(check_run(health_command))
                record_step("health_check", health_command, hcode, hout, claim=f"deploy health {plan.get('target')}", kind="deploy")
                if hcode != 0:
                    rollback_result = rollback_deploy(plan, runner=run, timeout=timeout, cwd=cwd)
    if rollback_result is not None:
        steps.extend(rollback_result.get("steps") or [])
        evidence.extend(rollback_result.get("evidence") or [])
        status = "rolled_back" if rollback_result.get("ok") else "rollback_failed"
    else:
        status = "deployed"
    payload = {
        "plan": plan,
        "status": status,
        "ok": status == "deployed",
        "steps": steps,
        "evidence": evidence,
        "rollback": rollback_result,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "recorded_at": _now_iso(),
    }
    receipt_id = ""
    try:
        from .receipts import append_receipt

        receipt = append_receipt(
            "deploy_completed" if status == "deployed" else "deploy_rolled_back",
            payload,
            work_item_id=str(plan.get("target") or ""),
            thread_id=plan.get("thread_id"),
            project_id=plan.get("project_id"),
        )
        if receipt is not None:
            receipt_id = receipt["receipt_id"]
    except Exception:
        pass
    payload["trust_receipt_id"] = receipt_id
    return payload
