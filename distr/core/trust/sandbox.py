"""Capability-scoped execution sandboxes for Trust Kernel work.

Two backends:
- ``worktree``: detached git worktree with a scrubbed environment; allowed for
  low-risk development work (capability tool checks still apply).
- ``container``: one-shot container (docker/podman) with read-only root,
  no-new-privileges, dropped capabilities, default-deny network, no ambient
  secrets, and an explicit rw/ro workspace mount. Required for read-only audits
  and high-risk/deep work; fails closed when unavailable.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .gate import trust_kernel_mode

DEFAULT_IMAGE = "python:3.12-slim"
_SANDBOX_ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL", "TZ")


class SandboxError(RuntimeError):
    """Base sandbox failure."""


class SandboxUnavailable(SandboxError):
    """The requested/required sandbox backend cannot run safely here."""


@dataclass
class SandboxSpec:
    backend: str
    project_root: str
    worktree_path: str
    contract_id: str = ""
    work_item_id: str = ""
    chunk_id: str = ""
    read_only: bool = False
    allowed_write_paths: list[str] = field(default_factory=list)
    network_policy: str = "deny"
    allowed_hosts: list[str] = field(default_factory=list)
    image: str = DEFAULT_IMAGE
    environment_digest: str = ""


@dataclass
class SandboxExecutionResult:
    ok: bool
    exit_code: int | None
    output: str
    duration_ms: int
    command: str
    backend: str
    environment_digest: str = ""
    timed_out: bool = False


def sandbox_backend_preference() -> str:
    env = os.environ.get("DECISIONS_TRUST_SANDBOX", "").strip().lower()
    if env:
        return _normalize_backend(env)
    try:
        from distr.core.settings import load_settings_from_db

        configured = str((load_settings_from_db() or {}).get("trust_sandbox_backend") or "auto").strip().lower()
        return _normalize_backend(configured)
    except Exception:
        return "auto"


def _normalize_backend(value: Any) -> str:
    text = str(value or "auto").strip().lower()
    if text in {"container", "docker", "podman", "sandbox"}:
        return "container"
    if text in {"worktree", "local", "local-worktree", "local_worktree"}:
        return "worktree"
    return "auto"


def container_runtime() -> str:
    configured = os.environ.get("DECISIONS_CONTAINER_RUNTIME", "").strip()
    if configured:
        return configured if shutil.which(configured) else ""
    for name in ("docker", "podman"):
        if shutil.which(name):
            return name
    return ""


def container_available() -> bool:
    return bool(container_runtime())


def _contract_for(work_item: dict[str, Any] | None, contract: dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(contract, dict):
        return contract
    if isinstance(work_item, dict) and isinstance(work_item.get("trust_contract"), dict):
        return work_item["trust_contract"]
    return {}


def _task_is_high_risk(work_item: dict[str, Any] | None, chunk: dict[str, Any] | None, contract: dict[str, Any]) -> bool:
    work_item = work_item if isinstance(work_item, dict) else {}
    chunk = chunk if isinstance(chunk, dict) else {}
    risk = str(chunk.get("risk") or work_item.get("risk") or contract.get("risk") or "low").lower()
    depth = str(chunk.get("depth") or work_item.get("depth") or contract.get("depth") or "surface").lower()
    return risk in {"high", "critical"} or depth == "deep"


def select_sandbox_backend(
    contract: dict[str, Any] | None = None,
    *,
    work_item: dict[str, Any] | None = None,
    chunk: dict[str, Any] | None = None,
    backend: str | None = None,
    force: bool = False,
) -> str:
    """Choose worktree vs container and fail closed when safety requires container."""
    contract = _contract_for(work_item, contract)
    requested = _normalize_backend(backend if backend is not None else sandbox_backend_preference())
    read_only = bool(contract.get("read_only") or (work_item or {}).get("read_only"))
    high_risk = _task_is_high_risk(work_item, chunk, contract)
    container_required = bool(read_only or high_risk)
    if requested == "auto":
        selected = "container" if container_required else "worktree"
    else:
        selected = requested
    if selected == "container" and not container_available():
        raise SandboxUnavailable(
            "Container sandbox is required for this work, but no container runtime (docker/podman) is available."
        )
    if selected == "worktree" and container_required and not force:
        if os.environ.get("DECISIONS_ALLOW_UNSANDBOXED_HIGH_RISK", "").strip().lower() not in {"1", "true", "yes"}:
            raise SandboxUnavailable(
                "High-risk or read-only work requires a container sandbox; an unsandboxed worktree is not allowed."
            )
    return selected


def sanitized_env(workdir: str, *, temp_dir: str = "") -> dict[str, str]:
    """Minimal environment with no ambient secrets or provider tokens."""
    env: dict[str, str] = {}
    for key in _SANDBOX_ENV_ALLOWLIST:
        value = os.environ.get(key)
        if value:
            env[key] = value
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    env["HOME"] = temp_dir or workdir
    env["TMPDIR"] = temp_dir or "/tmp"
    env["DECISIONS_SANDBOX"] = "1"
    return env


def environment_digest(spec: SandboxSpec) -> str:
    payload = {
        "backend": spec.backend,
        "image": spec.image,
        "read_only": spec.read_only,
        "network_policy": spec.network_policy,
        "allowed_hosts": sorted(spec.allowed_hosts),
        "allowed_write_paths": sorted(spec.allowed_write_paths),
        "env_keys": sorted(_SANDBOX_ENV_ALLOWLIST),
    }
    return hashlib.sha256(
        "|".join(f"{key}={value}" for key, value in sorted(payload.items())).encode("utf-8")
    ).hexdigest()[:32]


def build_container_command(spec: SandboxSpec, command: str) -> list[str]:
    """Build a one-shot hardened container invocation for ``command``."""
    runtime = container_runtime()
    if not runtime:
        raise SandboxUnavailable("No container runtime is available.")
    network = "none"
    if spec.network_policy == "allow":
        network = os.environ.get("DECISIONS_SANDBOX_NETWORK", "bridge")
    elif spec.network_policy == "allowlist":
        configured = os.environ.get("DECISIONS_SANDBOX_NETWORK", "").strip()
        if not configured:
            raise SandboxUnavailable(
                "Network allowlist work requires an explicitly configured sandbox network "
                "(DECISIONS_SANDBOX_NETWORK); implicit bridge access is denied."
            )
        network = configured
    source = spec.worktree_path or spec.project_root
    mode = "ro" if spec.read_only else "rw"
    image = str(spec.image or os.environ.get("DECISIONS_TRUST_SANDBOX_IMAGE", "") or DEFAULT_IMAGE)
    args = [
        runtime, "run", "--rm",
        "--read-only",
        "--network", network,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "256",
        "--memory", os.environ.get("DECISIONS_SANDBOX_MEMORY", "2g"),
        "--cpus", os.environ.get("DECISIONS_SANDBOX_CPUS", "2"),
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=128m",
        "--workdir", "/workspace",
        "-e", "HOME=/tmp",
        "-e", "TMPDIR=/tmp",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", "DECISIONS_SANDBOX=1",
        "--mount", f"type=bind,src={source},dst=/workspace,{mode}",
        image, "sh", "-lc", str(command or ""),
    ]
    return args


def _run_git(cwd: str | Path, *args: str, check: bool = True, timeout: int = 30) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "GIT_TERMINAL_PROMPT": "0",
    }
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True,
        timeout=timeout, check=check, env=env,
    )


def _redact(text: str) -> str:
    try:
        from distr.core.secret_redaction import redact_secrets

        return redact_secrets(str(text or ""))
    except Exception:
        return str(text or "")


def _create_detached_worktree(project_root: Path) -> Path:
    if not project_root.is_dir():
        raise SandboxError("Sandbox project folder is unavailable.")
    inside = _run_git(project_root, "rev-parse", "--is-inside-work-tree", check=False)
    if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
        raise SandboxError("Sandbox worktree backend requires a git project.")
    root_base = os.environ.get("DECISIONS_WORKTREES_DIR", "").strip()
    base = Path(root_base).expanduser() if root_base else Path.home() / ".decisions" / "worktrees"
    target = base / "trust" / f"sandbox-{secrets.token_hex(6)}"
    target.parent.mkdir(parents=True, exist_ok=True)
    result = _run_git(project_root, "worktree", "add", "--detach", str(target), "HEAD", check=False)
    if result.returncode != 0:
        raise SandboxError(f"Could not create sandbox worktree: {(result.stderr or result.stdout or '').strip()[:500]}")
    return target


def _remove_worktree(project_root: Path, worktree: Path) -> None:
    if not worktree:
        return
    try:
        _run_git(project_root, "worktree", "remove", "--force", str(worktree), check=False)
    except Exception:
        pass
    shutil.rmtree(worktree, ignore_errors=True)


class Sandbox:
    """Common sandbox interface."""
    backend = "base"

    def __init__(self, spec: SandboxSpec):
        self.spec = spec
        self.spec.environment_digest = environment_digest(self.spec)
        self._destroyed = False
        self._temp_dir = tempfile.mkdtemp(prefix="decisions-sandbox-")

    def execute(self, command: str, *, timeout: int = 120, cwd: str = "") -> SandboxExecutionResult:
        raise NotImplementedError

    def capture_diff(self) -> dict[str, Any]:
        raise NotImplementedError

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        shutil.rmtree(self._temp_dir, ignore_errors=True)

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.destroy()


class LocalWorktreeSandbox(Sandbox):
    backend = "worktree"

    @classmethod
    def create(
        cls,
        project_root: str | Path,
        *,
        contract: dict[str, Any] | None = None,
        work_item: dict[str, Any] | None = None,
        chunk: dict[str, Any] | None = None,
        force: bool = False,
    ) -> "LocalWorktreeSandbox":
        contract = _contract_for(work_item, contract)
        root = Path(project_root).expanduser().resolve()
        worktree = _create_detached_worktree(root)
        spec = SandboxSpec(
            backend="worktree", project_root=str(root), worktree_path=str(worktree),
            contract_id=str(contract.get("id") or ""),
            work_item_id=str((work_item or {}).get("id") or contract.get("work_item_id") or ""),
            chunk_id=str((chunk or {}).get("id") or ""),
            read_only=bool(contract.get("read_only") or (work_item or {}).get("read_only")),
            allowed_write_paths=list(contract.get("allowed_write_paths") or []),
            network_policy=str(contract.get("network_policy") or "deny"),
            allowed_hosts=list(contract.get("allowed_hosts") or []),
        )
        return cls(spec)

    def execute(self, command: str, *, timeout: int = 120, cwd: str = "") -> SandboxExecutionResult:
        workdir = Path(self.spec.worktree_path)
        if cwd:
            candidate = (workdir / cwd).resolve()
            if candidate != workdir and workdir not in candidate.parents:
                raise SandboxError("Sandbox working directory escapes the sandbox.")
            workdir = candidate
        started = time.monotonic()
        env = sanitized_env(str(workdir), temp_dir=self._temp_dir)
        try:
            proc = subprocess.run(
                str(command or ""), shell=True, cwd=str(workdir), capture_output=True, text=True,
                timeout=max(1, int(timeout)), env=env, check=False,
            )
            output = _redact((proc.stdout or "") + (proc.stderr or ""))
            return SandboxExecutionResult(
                ok=proc.returncode == 0, exit_code=int(proc.returncode), output=output,
                duration_ms=int((time.monotonic() - started) * 1000), command=str(command or ""),
                backend=self.backend, environment_digest=self.spec.environment_digest,
            )
        except subprocess.TimeoutExpired as exc:
            return SandboxExecutionResult(
                ok=False, exit_code=None, output=_redact(str(exc)), timed_out=True,
                duration_ms=int((time.monotonic() - started) * 1000), command=str(command or ""),
                backend=self.backend, environment_digest=self.spec.environment_digest,
            )

    def capture_diff(self) -> dict[str, Any]:
        worktree = self.spec.worktree_path
        if not worktree:
            return {"patch": "", "changed_paths": [], "file_hashes": {}}
        _run_git(worktree, "add", "-A", check=False)
        diff = _run_git(worktree, "diff", "--cached", "--binary", "HEAD", check=False)
        names = _run_git(worktree, "diff", "--cached", "--name-only", "HEAD", check=False)
        paths = [line.strip() for line in (names.stdout or "").splitlines() if line.strip()]
        hashes: dict[str, str] = {}
        for rel in paths:
            candidate = Path(worktree) / rel
            try:
                if candidate.is_file():
                    import hashlib as _hashlib

                    hashes[rel] = _hashlib.sha256(candidate.read_bytes()).hexdigest()
            except OSError:
                pass
        return {"patch": diff.stdout if diff.returncode == 0 else "", "changed_paths": paths, "file_hashes": hashes}

    def destroy(self) -> None:
        if self._destroyed:
            return
        worktree = Path(self.spec.worktree_path) if self.spec.worktree_path else None
        if worktree is not None:
            _remove_worktree(Path(self.spec.project_root), worktree)
        super().destroy()


class ContainerSandbox(Sandbox):
    backend = "container"

    @classmethod
    def create(
        cls,
        project_root: str | Path,
        *,
        contract: dict[str, Any] | None = None,
        work_item: dict[str, Any] | None = None,
        chunk: dict[str, Any] | None = None,
    ) -> "ContainerSandbox":
        if not container_available():
            raise SandboxUnavailable("Container sandbox requires docker or podman.")
        contract = _contract_for(work_item, contract)
        root = Path(project_root).expanduser().resolve()
        read_only = bool(contract.get("read_only") or (work_item or {}).get("read_only"))
        worktree_path = str(root)
        owns_worktree = False
        if not read_only:
            worktree = _create_detached_worktree(root)
            worktree_path = str(worktree)
            owns_worktree = True
        spec = SandboxSpec(
            backend="container", project_root=str(root), worktree_path=worktree_path,
            contract_id=str(contract.get("id") or ""),
            work_item_id=str((work_item or {}).get("id") or contract.get("work_item_id") or ""),
            chunk_id=str((chunk or {}).get("id") or ""),
            read_only=read_only,
            allowed_write_paths=list(contract.get("allowed_write_paths") or []),
            network_policy=str(contract.get("network_policy") or "deny"),
            allowed_hosts=list(contract.get("allowed_hosts") or []),
            image=str(contract.get("sandbox_image") or os.environ.get("DECISIONS_TRUST_SANDBOX_IMAGE", "") or DEFAULT_IMAGE),
        )
        sandbox = cls(spec)
        sandbox._owns_worktree = owns_worktree
        return sandbox

    def execute(self, command: str, *, timeout: int = 120, cwd: str = "") -> SandboxExecutionResult:
        args = build_container_command(self.spec, command)
        started = time.monotonic()
        env = sanitized_env(self.spec.project_root, temp_dir=self._temp_dir)
        try:
            proc = subprocess.run(
                args, capture_output=True, text=True, timeout=max(1, int(timeout)), env=env, check=False,
            )
            output = _redact((proc.stdout or "") + (proc.stderr or ""))
            return SandboxExecutionResult(
                ok=proc.returncode == 0, exit_code=int(proc.returncode), output=output,
                duration_ms=int((time.monotonic() - started) * 1000), command=str(command or ""),
                backend=self.backend, environment_digest=self.spec.environment_digest,
            )
        except subprocess.TimeoutExpired as exc:
            return SandboxExecutionResult(
                ok=False, exit_code=None, output=_redact(str(exc)), timed_out=True,
                duration_ms=int((time.monotonic() - started) * 1000), command=str(command or ""),
                backend=self.backend, environment_digest=self.spec.environment_digest,
            )

    def capture_diff(self) -> dict[str, Any]:
        if self.spec.read_only or not getattr(self, "_owns_worktree", False):
            return {"patch": "", "changed_paths": [], "file_hashes": {}}
        worktree = self.spec.worktree_path
        _run_git(worktree, "add", "-A", check=False)
        diff = _run_git(worktree, "diff", "--cached", "--binary", "HEAD", check=False)
        names = _run_git(worktree, "diff", "--cached", "--name-only", "HEAD", check=False)
        return {
            "patch": diff.stdout if diff.returncode == 0 else "",
            "changed_paths": [line.strip() for line in (names.stdout or "").splitlines() if line.strip()],
            "file_hashes": {},
        }

    def destroy(self) -> None:
        if self._destroyed:
            return
        if getattr(self, "_owns_worktree", False) and self.spec.worktree_path:
            _remove_worktree(Path(self.spec.project_root), Path(self.spec.worktree_path))
        super().destroy()


def create_sandbox(
    project_root: str | Path,
    *,
    contract: dict[str, Any] | None = None,
    work_item: dict[str, Any] | None = None,
    chunk: dict[str, Any] | None = None,
    backend: str | None = None,
    force: bool = False,
) -> Sandbox:
    selected = select_sandbox_backend(
        contract, work_item=work_item, chunk=chunk, backend=backend, force=force,
    )
    if selected == "container":
        return ContainerSandbox.create(project_root, contract=contract, work_item=work_item, chunk=chunk)
    return LocalWorktreeSandbox.create(project_root, contract=contract, work_item=work_item, chunk=chunk, force=force)
