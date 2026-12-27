"""On-demand Avatar Pack Hub client for lean DecisionsAI installs.

Only ``oracle`` ships in the core install; every additional avatar pack lives on
``https://decisions.tensology.com/downloads/avatars/`` and is downloaded,
SHA-256 verified, and validated on demand.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
from typing import Any, Callable
import urllib.request
from urllib.parse import urlparse
import zipfile

from distr.core.skin_config import parse as parse_skin_config, validate as validate_skin_config

AVATAR_HUB_MANIFEST = "https://decisions.tensology.com/downloads/avatars/manifest.json"
BUILTIN_CORE_AVATAR = "oracle"
_ALLOWED_HUB_HOST = "decisions.tensology.com"
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MAX_PACK_BYTES = 200_000_000  # 200 MB safety ceiling


def _default_avatars_dir() -> Path:
    from distr.core.paths import AVATARS_DIR

    return Path(AVATARS_DIR)


def _validate_slug(slug: str) -> str:
    clean = (slug or "").strip().lower()
    if not _SLUG_RE.match(clean):
        raise ValueError(f"Invalid avatar pack slug: {slug!r}")
    return clean


def _validate_hub_url(raw_url: str, *, allow_local: bool = False) -> str:
    parsed = urlparse((raw_url or "").strip())
    if allow_local and parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        return raw_url.strip()
    if parsed.scheme != "https" or parsed.netloc != _ALLOWED_HUB_HOST:
        raise ValueError(f"Untrusted avatar hub URL: {raw_url!r}")
    return raw_url.strip()


def fetch_avatar_manifest(
    *,
    manifest_url: str = AVATAR_HUB_MANIFEST,
    timeout: float = 15.0,
    allow_local: bool = False,
) -> dict[str, dict[str, Any]]:
    """Fetch the central avatar pack manifest from decisions.tensology.com."""
    url = _validate_hub_url(manifest_url, allow_local=allow_local)
    with urllib.request.urlopen(url, timeout=timeout) as response:
        payload = json.loads(response.read(256 * 1024).decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Avatar manifest must be a JSON object")
    out: dict[str, dict[str, Any]] = {}
    for slug, meta in payload.items():
        if isinstance(slug, str) and _SLUG_RE.match(slug) and isinstance(meta, dict):
            out[slug] = meta
    return out


def list_avatar_packs(
    *,
    avatars_dir: Path | str | None = None,
    manifest_url: str = AVATAR_HUB_MANIFEST,
    allow_local: bool = False,
) -> list[dict[str, Any]]:
    """Return remote avatar packs annotated with local installation status."""
    root = Path(avatars_dir) if avatars_dir is not None else _default_avatars_dir()
    manifest = fetch_avatar_manifest(manifest_url=manifest_url, allow_local=allow_local)
    packs: list[dict[str, Any]] = []
    for slug, meta in sorted(manifest.items()):
        installed = (root / slug / "skin.json").is_file()
        packs.append(
            {
                "slug": slug,
                "name": str(meta.get("name") or slug.replace("-", " ").title()),
                "description": str(meta.get("description") or ""),
                "bytes": int(meta.get("bytes") or 0),
                "preview_url": str(meta.get("preview_url") or ""),
                "installed": installed,
                "builtin": slug == BUILTIN_CORE_AVATAR,
            }
        )
    return packs


def _safe_extract_zip(archive_path: Path, destination: Path) -> Path:
    """Extract *archive_path* into *destination* with strict zip-slip protection."""
    dest_resolved = destination.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for member in zf.infolist():
            member_path = Path(member.filename)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"Unsafe path in avatar archive: {member.filename!r}")
            target = (destination / member_path).resolve()
            if not target.is_relative_to(dest_resolved):
                raise ValueError(f"Archive entry escapes target directory: {member.filename!r}")
        zf.extractall(destination)

    # Support archives whose root is either skin.json directly or a single nested folder.
    if (destination / "skin.json").is_file():
        return destination
    subdirs = [p for p in destination.iterdir() if p.is_dir() and not p.name.startswith("__")]
    if len(subdirs) == 1 and (subdirs[0] / "skin.json").is_file():
        return subdirs[0]
    raise ValueError("Avatar archive does not contain a valid skin.json")


def download_avatar_pack(
    slug: str,
    *,
    avatars_dir: Path | str | None = None,
    manifest_url: str = AVATAR_HUB_MANIFEST,
    progress: Callable[[int, int], None] | None = None,
    cancelled: threading.Event | None = None,
    allow_local: bool = False,
) -> Path:
    """Download, verify SHA-256, validate skin.json, and atomically install an avatar pack."""
    clean_slug = _validate_slug(slug)
    root = Path(avatars_dir) if avatars_dir is not None else _default_avatars_dir()
    root.mkdir(parents=True, exist_ok=True)

    manifest = fetch_avatar_manifest(manifest_url=manifest_url, allow_local=allow_local)
    if clean_slug not in manifest:
        raise KeyError(f"Avatar pack not found in hub manifest: {clean_slug!r}")
    meta = manifest[clean_slug]

    pack_url = _validate_hub_url(str(meta.get("url") or ""), allow_local=allow_local)
    expected_sha = str(meta.get("sha256") or "").strip().lower()
    if len(expected_sha) != 64:
        raise ValueError(f"Avatar pack {clean_slug!r} is missing a valid SHA-256 digest")
    declared_bytes = int(meta.get("bytes") or 0)
    if declared_bytes <= 0 or declared_bytes > _MAX_PACK_BYTES:
        raise ValueError(f"Avatar pack {clean_slug!r} has invalid declared size: {declared_bytes}")

    cancel_event = cancelled or threading.Event()
    with tempfile.TemporaryDirectory(prefix=f"avatar-{clean_slug}-", dir=root) as tmp:
        tmp_path = Path(tmp)
        archive_path = tmp_path / f"{clean_slug}.zip"
        sha = hashlib.sha256()
        received = 0
        with urllib.request.urlopen(pack_url, timeout=30) as response, archive_path.open("wb") as out:
            while True:
                if cancel_event.is_set():
                    raise InterruptedError("Avatar pack download cancelled")
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                received += len(chunk)
                if received > declared_bytes:
                    raise ValueError("Avatar pack download exceeds declared size")
                out.write(chunk)
                sha.update(chunk)
                if progress is not None:
                    progress(received, declared_bytes)

        actual_sha = sha.hexdigest().lower()
        if actual_sha != expected_sha:
            raise ValueError(f"SHA-256 mismatch for avatar pack {clean_slug!r}")

        extract_dir = tmp_path / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        skin_root = _safe_extract_zip(archive_path, extract_dir)

        config = parse_skin_config((skin_root / "skin.json").read_text(encoding="utf-8"))
        errors = validate_skin_config(config)
        if errors:
            raise ValueError(f"Invalid skin.json in avatar pack {clean_slug!r}: {'; '.join(errors)}")

        target = root / clean_slug
        backup = root / f".{clean_slug}.old.{os.getpid()}"
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        if target.exists():
            os.replace(target, backup)
        try:
            shutil.move(str(skin_root), str(target))
        except Exception:
            if backup.exists() and not target.exists():
                os.replace(backup, target)
            raise
        finally:
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
        return target


def remove_avatar_pack(slug: str, *, avatars_dir: Path | str | None = None) -> bool:
    """Uninstall a downloaded avatar pack. The core ``oracle`` avatar cannot be removed."""
    clean_slug = _validate_slug(slug)
    if clean_slug == BUILTIN_CORE_AVATAR:
        raise ValueError("The built-in Oracle avatar cannot be removed")
    root = Path(avatars_dir) if avatars_dir is not None else _default_avatars_dir()
    target = (root / clean_slug).resolve()
    if not target.is_relative_to(root.resolve()) or not target.exists():
        return False
    shutil.rmtree(target)
    return True
