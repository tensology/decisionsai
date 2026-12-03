"""Verify a scratch copy of dirty PMC source with OS-enforced confinement."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import tempfile
import stat
import time

from distr.core.secret_redaction import is_secret_file


_OMIT = {".git", ".decisions", ".venv", "venv", "node_modules", "vendor", "__pycache__", ".pytest_cache",
         ".mypy_cache", ".ruff_cache", "media", "uploads", "logs", "backups", "runtime", "staticfiles", "build", "dist"}
_DATABASES = {".db", ".sqlite", ".sqlite3", ".sql", ".dump"}


def _snapshot(root, destination=None, *, deadline=None):
    manifest, total, omitted, entries = {}, 0, 0, 0
    def copy(folder, descriptor):
        nonlocal total, omitted, entries
        names = []
        with os.scandir(descriptor) as children:
            for child in children:
                entries += 1
                if entries > 10000 or deadline is not None and time.monotonic() >= deadline:
                    raise ValueError("PMC verification snapshot exceeded its entry or shared time bound.")
                names.append(child.name)
        for name in sorted(names):
            path = folder / name
            relative = path.relative_to(root)
            observed = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if stat.S_ISLNK(observed.st_mode) or path.name in _OMIT or is_secret_file(path) or path.suffix.lower() in _DATABASES:
                omitted += 1
                continue
            if stat.S_ISDIR(observed.st_mode):
                if destination is not None:
                    (destination / relative).mkdir(parents=True, exist_ok=True)
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                try:
                    copy(path, child)
                finally:
                    os.close(child)
            elif stat.S_ISREG(observed.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
                with os.fdopen(child, "rb") as source:
                    current = os.fstat(source.fileno())
                    if not stat.S_ISREG(current.st_mode):
                        raise ValueError("PMC source type changed during snapshot collection.")
                    raw = source.read(8 * 1024 * 1024 + 1)
                total += len(raw)
                if len(raw) > 8 * 1024 * 1024 or total > 64 * 1024 * 1024 or len(manifest) >= 5000:
                    raise ValueError("PMC verification source exceeds its bounded snapshot size.")
                permissions = current.st_mode & 0o777
                manifest[str(relative)] = {"sha256": hashlib.sha256(raw).hexdigest(), "mode": permissions}
                if destination is not None:
                    target = destination / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(raw)
                    target.chmod(permissions)
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        copy(root, descriptor)
    finally:
        os.close(descriptor)
    return manifest, omitted


def run_verification(root, command, *, timeout, cancel_event, working_directory="."):
    """Commands run only in scratch; unavailable confinement never falls back to the checkout."""
    from scripts.enforce_3_revert_test import isolated_run
    argv = shlex.split(command)
    forbidden = re.compile(r"(?:^|[/_.-])(?:git|deploy|deployment|backup|dumpdata|loaddata|migrate|curl|wget|ssh|scp|psql|pg_dump(?:all)?|mysql|mysqldump|sqlite3)(?:$|[/_.-])", re.I)
    if not argv or any(forbidden.search(token) for token in argv) or any(token in {";", "&&", "||", "|", ">", ">>"} for token in argv):
        raise ValueError("PMC command refused: commit, push, deploy, database and integration actions are prohibited.")
    if cancel_event.is_set():
        raise ValueError("PMC verification was cancelled before execution.")
    root = Path(root).resolve(strict=True)
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(prefix="decisions-pmc-verification-") as temporary:
        temp = Path(temporary).resolve()
        scratch = temp / "source"
        scratch.mkdir()
        manifest, omitted = _snapshot(root, scratch, deadline=deadline)
        digest = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        cwd = (scratch / working_directory).resolve(strict=True)
        if not cwd.is_relative_to(scratch) or not cwd.is_dir():
            raise ValueError("PMC verification working directory escapes its snapshot.")
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("PMC verification exceeded its shared time bound before execution.")
            process = isolated_run(argv, cwd, temp, timeout=remaining, capture=True, cancellation_event=cancel_event)
        finally:
            after, _ = _snapshot(root, deadline=deadline)
            if manifest != after:
                raise ValueError("PMC source changed during verification; the snapshot result is stale.")
        if cancel_event.is_set():
            raise ValueError("PMC verification was cancelled; completion is unverified.")
        scratch_after, _ = _snapshot(scratch, deadline=deadline)
        if any(scratch_after.get(path) != fingerprint for path, fingerprint in manifest.items()):
            raise ValueError("A PMC snapshot input changed during verification; the result is unverified.")
        if cancel_event.is_set():
            raise ValueError("PMC verification was cancelled; completion is unverified.")
        receipt = {"kind": "uncommitted_working_snapshot", "snapshot_sha256": digest, "source_unchanged": manifest == after,
                   "snapshot_inputs_unchanged": True,
                   "file_count": len(manifest), "omitted_entries": omitted, "confinement": "os_scratch_only",
                   "limitations": "Scratch source verification only; secrets, databases, runtime data, vendor dependencies and generated output omitted. No committed, deployed or live result is proved."}
        return process, receipt
