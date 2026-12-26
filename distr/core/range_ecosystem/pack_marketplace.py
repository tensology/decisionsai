"""Phase 5.3 — Fail-Closed Signed Optional Pack Marketplace Wrapper.

Builds directly on ``distr.core.packs.pack`` (Ed25519 + macOS Keychain key custody)
to enforce that optional domain packs cannot be installed unless cryptographic
verification succeeds first.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from distr.core.packs.pack import (
    install_pack,
    list_packs,
    verify_installed_packs,
    verify_pack,
)


class PackVerificationError(RuntimeError):
    """Raised when an optional pack fails cryptographic or manifest verification."""


def install_verified_pack(
    pack_path: Path | str,
    *,
    dest_dir: Path | None = None,
) -> dict[str, Any]:
    """Verify an optional pack fail-closed before installing into the local root."""
    src = Path(pack_path)
    if not src.exists():
        raise PackVerificationError(f"Pack not found: {src}")

    verdict = verify_pack(src)
    if not verdict.get("ok"):
        errors = verdict.get("errors") or [verdict.get("error") or "signature verification failed"]
        raise PackVerificationError(f"Refused untrusted pack {src.name}: {'; '.join(map(str, errors))}")

    installed = install_pack(src.name, target_root=dest_dir) if dest_dir else install_pack(src.name)
    return {"ok": True, "verification": verdict, "installed": installed}


def marketplace_status(root: Path | str | None = None) -> dict[str, Any]:
    """Return installed optional packs and their current signature verification status."""
    packs = list_packs()
    verification = verify_installed_packs(root) if root is not None else {"ok": True, "packs": packs}
    return {"packs": packs, "verification": verification}
