"""Pack publisher key custody: macOS Keychain by default, explicit file store for CI/dev.

Backend selection:
- ``DECISIONS_PACK_KEYSTORE=keychain|file`` explicit override;
- explicit ``DECISIONS_PACK_KEYS_DIR`` / ``DECISIONS_PACK_SIGNING_KEY_FILE`` implies file (hermetic
  tests/CI);
- otherwise macOS ``security`` Keychain when available, else file.
Private keys never live in the repo for real distribution; public keys stay in
``packs/publisher_keys``. Rotation records revoked fingerprints in ``revoked.json``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

SERVICE = "decisionsai.pack.keys"


def keychain_bin() -> str:
    return (os.environ.get("DECISIONS_KEYCHAIN_BIN") or "security").strip() or "security"


def keychain_available() -> bool:
    if not sys.platform == "darwin":
        bin_name = (os.environ.get("DECISIONS_KEYCHAIN_BIN") or "").strip()
        return bool(bin_name and Path(bin_name).is_file())
    return True


class KeychainStore:
    """Thin wrapper over macOS `security` generic-password storage (stubable via env)."""

    def __init__(self, service: str = SERVICE):
        self.service = service

    def _run(self, args: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([keychain_bin(), *args], input=input_text, capture_output=True,
                              text=True, timeout=15, check=False)

    def set(self, publisher: str, secret_b64: str) -> None:
        proc = self._run(["add-generic-password", "-U", "-a", publisher, "-s", self.service,
                          "-w", secret_b64])
        if proc.returncode != 0:
            raise RuntimeError(f"keychain store failed: {(proc.stderr or proc.stdout).strip()[:200]}")

    def get(self, publisher: str) -> str | None:
        proc = self._run(["find-generic-password", "-a", publisher, "-s", self.service, "-w"])
        if proc.returncode != 0:
            return None
        value = (proc.stdout or "").strip()
        return value or None

    def delete(self, publisher: str) -> bool:
        proc = self._run(["delete-generic-password", "-a", publisher, "-s", self.service])
        return proc.returncode == 0

    def describe(self) -> dict[str, Any]:
        return {"backend": "keychain", "service": self.service, "binary": keychain_bin()}


def keychain_test_available() -> bool:
    return keychain_available()


def backend() -> str:
    explicit = (os.environ.get("DECISIONS_PACK_KEYSTORE") or "").strip().lower()
    if explicit in ("keychain", "file"):
        return explicit
    if (os.environ.get("DECISIONS_PACK_KEYS_DIR") or "").strip() or \
       (os.environ.get("DECISIONS_PACK_SIGNING_KEY_FILE") or "").strip():
        return "file"
    return "keychain" if keychain_available() else "file"


def store_private_seed_file(path: Path, seed_b64: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(seed_b64 + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_file_seed(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8").strip() or None


def _revoked_path() -> Path:
    from distr.core.packs.pack import _publisher_keys_dir

    return _publisher_keys_dir() / "revoked.json"


def revoked_fingerprints() -> list[dict[str, Any]]:
    import json

    path = _revoked_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("revoked") if isinstance(data, dict) else data
        return [r for r in (rows or []) if isinstance(r, dict)]
    except Exception:
        return []


def record_revocation(publisher: str, fingerprint: str, reason: str = "rotated") -> Path:
    import json
    from datetime import datetime, timezone

    path = _revoked_path()
    rows = revoked_fingerprints()
    if not any(r.get("fingerprint") == fingerprint for r in rows):
        rows.append({"publisher": publisher, "fingerprint": fingerprint, "reason": reason,
                     "revoked_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": 1, "revoked": rows}, indent=2) + "\n", encoding="utf-8")
    return path


def is_revoked(fingerprint: str) -> bool:
    return any(r.get("fingerprint") == fingerprint for r in revoked_fingerprints())


def store_private_seed(publisher: str, seed_b64: str, *, file_path: Path | None = None) -> dict[str, Any]:
    b = backend()
    if b == "keychain":
        store = KeychainStore()
        store.set(publisher, seed_b64)
        return {"backend": "keychain", "private_key_path": f"keychain:{SERVICE}:{publisher}"}
    if file_path is None:
        raise ValueError("file backend requires file_path")
    store_private_seed_file(file_path, seed_b64)
    return {"backend": "file", "private_key_path": str(file_path)}


def load_private_seed(publisher: str, *, file_path: Path | None = None) -> str | None:
    b = backend()
    if b == "keychain":
        seed = KeychainStore().get(publisher)
        if seed:
            return seed
        if file_path is not None:
            return load_file_seed(file_path)
        return None
    if file_path is None:
        return None
    return load_file_seed(file_path)


def custody_description() -> dict[str, Any]:
    b = backend()
    if b == "keychain":
        return KeychainStore().describe()
    return {"backend": "file", "note": "explicit keys dir / CI override"}
