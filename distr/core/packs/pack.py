"""Signed, hash-locked skill/policy packs + install wizard + public catalog site.

Pack layout::

    packs/<pack_id>/
      manifest.json      id, name, version, publisher, tier, description, skills, evals, policies,
                         pack_hash, signature, signing_key_fingerprint
      skills/<id>/SKILL.md
      evals/<id>.json
      policies/*.toml    (optional)

``sign_pack`` hashes every file (rel:sha256) into ``pack_hash`` and HMAC-signs the manifest with
the shared local trust signing key; ``verify_pack`` fails closed on any tampered/missing/extra file.
Installed packs are hash-locked in ``skills-lock.json`` and verified by
``decisions skills doctor --verify-pack`` / ``decisions packs doctor``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[3]
PACKS_DIR = PROJECT_ROOT / "packs"
PACK_SCHEMA = 1
_PACK_FILES_SKIP = {".DS_Store", "__pycache__"}


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def packs_dir() -> Path:
    return Path(os.environ.get("DECISIONS_PACKS_DIR") or PACKS_DIR)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_map(pack_dir: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in sorted(pack_dir.rglob("*"), key=lambda p: p.as_posix()):
        if not path.is_file():
            continue
        rel = path.relative_to(pack_dir).as_posix()
        if rel == "manifest.json" or any(part in _PACK_FILES_SKIP for part in path.parts):
            continue
        files[rel] = _sha256_file(path)
    return files


def _pack_hash(files: dict[str, str]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(f"{rel}:{files[rel]}\n".encode("utf-8"))
    return digest.hexdigest()


def _publisher_keys_dir() -> Path:
    explicit = (os.environ.get("DECISIONS_PACK_PUBLIC_KEYS_DIR") or "").strip()
    if explicit:
        return Path(explicit)
    return packs_dir() / "publisher_keys"


def _publisher_private_dir() -> Path:
    override = (os.environ.get("DECISIONS_PACK_KEYS_DIR") or "").strip()
    if override:
        return Path(override)
    return packs_dir() / ".keys"


def _pub_key_path(publisher: str) -> Path:
    return _publisher_keys_dir() / f"{_safe_publisher(publisher)}.pub"


def _priv_key_path(publisher: str) -> Path:
    explicit = (os.environ.get("DECISIONS_PACK_SIGNING_KEY_FILE") or "").strip()
    if explicit:
        return Path(explicit)
    return _publisher_private_dir() / f"{_safe_publisher(publisher)}.key"


def _safe_publisher(publisher: str) -> str:
    return "".join(c for c in str(publisher or "unknown").lower() if c.isalnum() or c in "-_") or "unknown"


def keygen(publisher: str = "decisionsai", *, force: bool = False) -> dict[str, Any]:
    """Generate an Ed25519 keypair for a pack publisher (public key in packs/publisher_keys/).

    Private key custody: macOS Keychain by default; explicit DECISIONS_PACK_KEYS_DIR /
    DECISIONS_PACK_SIGNING_KEY_FILE (or DECISIONS_PACK_KEYSTORE=file) uses file storage for CI/dev.
    """
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from . import keycustody

    pub_path = _pub_key_path(publisher)
    priv_path = _priv_key_path(publisher)
    backend = keycustody.backend()
    existing_seed = keycustody.load_private_seed(publisher, file_path=priv_path)
    if pub_path.is_file() and existing_seed and not force:
        pub = _raw_public_bytes(pub_path)
        return {"publisher": publisher, "public_key_path": str(pub_path),
                "private_key_path": str(priv_path) if backend == "file"
                else f"keychain:{keycustody.SERVICE}:{publisher}",
                "fingerprint": hashlib.sha256(pub).hexdigest()[:16], "created": False,
                "backend": backend}
    private = Ed25519PrivateKey.generate()
    priv_bytes = private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                       serialization.NoEncryption())
    pub_bytes = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    pub_path.parent.mkdir(parents=True, exist_ok=True)
    pub_path.write_text(base64.b64encode(pub_bytes).decode("ascii") + "\n", encoding="utf-8")
    stored = keycustody.store_private_seed(publisher, base64.b64encode(priv_bytes).decode("ascii"),
                                           file_path=priv_path)
    return {"publisher": publisher, "public_key_path": str(pub_path),
            "private_key_path": stored["private_key_path"],
            "fingerprint": hashlib.sha256(pub_bytes).hexdigest()[:16], "created": True,
            "backend": stored["backend"]}


def rotate_publisher_key(publisher: str = "decisionsai") -> dict[str, Any]:
    """Rotate a publisher keypair: generate new keys, revoke the old fingerprint, update pub key."""
    from . import keycustody

    pub_path = _pub_key_path(publisher)
    old_fp = ""
    if pub_path.is_file():
        old_fp = hashlib.sha256(_raw_public_bytes(pub_path)).hexdigest()[:16]
    info = keygen(publisher, force=True)
    revoked_path = ""
    if old_fp:
        revoked_path = str(keycustody.record_revocation(publisher, old_fp, reason="rotated"))
    return {"publisher": publisher, "old_fingerprint": old_fp,
            "new_fingerprint": info["fingerprint"], "created": info["created"],
            "backend": info.get("backend"), "public_key_path": info["public_key_path"],
            "revoked_path": revoked_path}


def _raw_public_bytes(path: Path) -> bytes:
    import base64

    return base64.b64decode(path.read_text(encoding="utf-8").strip())


def _key_fingerprint(publisher: str = "decisionsai") -> str:
    pub_path = _pub_key_path(publisher)
    if pub_path.is_file():
        return hashlib.sha256(_raw_public_bytes(pub_path)).hexdigest()[:16]
    return ""


def _signed_payload(pack_hash: str, manifest: dict[str, Any]) -> bytes:
    manifest_wo_sig = {k: v for k, v in manifest.items() if k not in {
        "signature", "signature_scheme", "pack_hash", "signed_at", "signing_key_fingerprint",
        "publisher_key_fingerprint"}}
    return (pack_hash + "|" + json.dumps(manifest_wo_sig, sort_keys=True, separators=(",", ":"),
                                         default=str)).encode("utf-8")


def _sign_payload(pack_hash: str, manifest: dict[str, Any], publisher: str) -> str:
    """Ed25519-sign the pack hash + canonical manifest with the publisher's private key."""
    import base64

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from . import keycustody

    priv_path = _priv_key_path(publisher)
    seed_b64 = keycustody.load_private_seed(publisher, file_path=priv_path)
    if not seed_b64:
        keygen(publisher)
        seed_b64 = keycustody.load_private_seed(publisher, file_path=priv_path)
    if not seed_b64:
        raise RuntimeError(f"no private key available for publisher {publisher!r}")
    seed = base64.b64decode(seed_b64)
    private = Ed25519PrivateKey.from_private_bytes(seed)
    return base64.b64encode(private.sign(_signed_payload(pack_hash, manifest))).decode("ascii")


def _eval_coverage(pack_dir: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    skill_ids = [str(s) for s in (manifest.get("skills") or []) if str(s)]
    evals_dir = pack_dir / "evals"
    covered: list[str] = []
    for skill_id in skill_ids:
        eval_file = evals_dir / f"{skill_id}.json"
        if eval_file.is_file():
            try:
                case = json.loads(eval_file.read_text(encoding="utf-8"))
                if isinstance(case, dict) and (case.get("trigger") or {}).get("positive"):
                    covered.append(skill_id)
            except Exception:
                continue
    return {"skills": len(skill_ids), "evals": len(covered),
            "coverage": round(len(covered) / len(skill_ids), 4) if skill_ids else 0.0,
            "missing": sorted(set(skill_ids) - set(covered))}


def sign_pack(pack_dir: str | Path, *, publisher: str | None = None, receipt: bool = True) -> dict[str, Any]:
    """Compute the pack hash + HMAC signature and write manifest.json (updates metadata from files)."""
    directory = Path(pack_dir).expanduser().resolve()
    manifest_path = directory / "manifest.json"
    existing: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    skills_root = directory / "skills"
    skill_ids = sorted(p.name for p in skills_root.iterdir() if (p / "SKILL.md").is_file()) if skills_root.is_dir() else []
    evals_dir = directory / "evals"
    eval_files = sorted(p.relative_to(directory).as_posix() for p in evals_dir.glob("*.json")) if evals_dir.is_dir() else []
    policy_dir = directory / "policies"
    policies = sorted(p.name for p in policy_dir.glob("*.toml")) if policy_dir.is_dir() else []
    manifest = {
        "schema": PACK_SCHEMA,
        "id": str(existing.get("id") or directory.name),
        "name": str(existing.get("name") or directory.name.replace("-", " ").title()),
        "version": str(existing.get("version") or "1.0.0"),
        "publisher": str(publisher or existing.get("publisher") or "unknown"),
        "tier": str(existing.get("tier") or "domain"),
        "description": str(existing.get("description") or ""),
        "license": str(existing.get("license") or "MIT"),
        "skills": skill_ids,
        "evals": eval_files,
        "policies": policies,
        "signed_at": _now(),
    }
    files = _file_map(directory)
    pack_hash = _pack_hash(files)
    manifest["pack_hash"] = pack_hash
    manifest["signature_scheme"] = "ed25519"
    manifest["signing_key_fingerprint"] = _key_fingerprint(str(manifest["publisher"]))
    manifest["signature"] = _sign_payload(pack_hash, manifest, str(manifest["publisher"]))
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    coverage = _eval_coverage(directory, manifest)
    if receipt:
        try:
            from distr.core.trust.receipts import append_receipt

            append_receipt("pack_signed", {"pack_id": manifest["id"], "version": manifest["version"],
                                           "publisher": manifest["publisher"], "pack_hash": pack_hash,
                                           "skills": len(skill_ids), "eval_coverage": coverage["coverage"]})
        except Exception:
            pass
    return {"ok": True, "manifest": manifest, "pack_hash": pack_hash, "eval_coverage": coverage,
            "manifest_path": str(manifest_path)}


def verify_pack(pack_dir: str | Path) -> dict[str, Any]:
    """Verify a pack's manifest signature, file hashes and eval coverage (fail closed)."""
    directory = Path(pack_dir).expanduser().resolve()
    manifest_path = directory / "manifest.json"
    issues: list[str] = []
    if not manifest_path.is_file():
        return {"ok": False, "issues": ["manifest.json missing"], "pack_dir": str(directory)}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "issues": [f"manifest unreadable: {exc}"], "pack_dir": str(directory)}
    files = _file_map(directory)
    actual_hash = _pack_hash(files)
    if not manifest.get("signature"):
        issues.append("pack is unsigned")
    if str(manifest.get("pack_hash") or "") != actual_hash:
        issues.append("pack_hash mismatch (files changed since signing)")
    pub_path = _pub_key_path(str(manifest.get("publisher") or "unknown"))
    if not pub_path.is_file():
        issues.append(f"no publisher public key for {manifest.get('publisher')!r} (add packs/publisher_keys/<publisher>.pub)")
    else:
        try:
            import base64

            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            pub_bytes = _raw_public_bytes(pub_path)
            pub = Ed25519PublicKey.from_public_bytes(pub_bytes)
            sig = base64.b64decode(str(manifest.get("signature") or ""))
            try:
                pub.verify(sig, _signed_payload(actual_hash, manifest))
            except InvalidSignature:
                issues.append("signature invalid for this publisher key")
            fingerprint = hashlib.sha256(pub_bytes).hexdigest()[:16]
            if manifest.get("signing_key_fingerprint") and manifest["signing_key_fingerprint"] != fingerprint:
                issues.append("publisher key fingerprint mismatch")
            from . import keycustody

            for fp in {fingerprint, str(manifest.get("signing_key_fingerprint") or "")}:
                if fp and keycustody.is_revoked(fp):
                    issues.append(f"publisher key revoked (rotated): {fp}")
        except Exception as exc:  # noqa: BLE001
            issues.append(f"signature verification error: {exc}")
    if not issues:
        from . import keycustody as _kc

        mfp = str(manifest.get("signing_key_fingerprint") or "")
        if mfp and _kc.is_revoked(mfp):
            issues.append(f"publisher key revoked (rotated): {mfp}")
    coverage = _eval_coverage(directory, manifest)
    listed_evals = set(manifest.get("evals") or [])
    missing_eval_files = sorted(str(e) for e in listed_evals if e not in files)
    if missing_eval_files:
        issues.append(f"manifest lists missing eval files: {missing_eval_files}")
    verified = not issues
    badge = "verified" if verified and coverage["coverage"] >= 1.0 else (
        "verified-no-evals" if verified else "unsigned")
    return {
        "ok": verified,
        "pack_id": manifest.get("id"),
        "name": manifest.get("name"),
        "version": manifest.get("version"),
        "publisher": manifest.get("publisher"),
        "tier": manifest.get("tier"),
        "skills": manifest.get("skills") or [],
        "evals": manifest.get("evals") or [],
        "policies": manifest.get("policies") or [],
        "pack_hash": actual_hash,
        "signature_fingerprint": manifest.get("signing_key_fingerprint"),
        "signed_at": manifest.get("signed_at"),
        "eval_coverage": coverage,
        "badge": badge,
        "issues": issues,
        "pack_dir": str(directory),
    }


def _resolve_pack(pack_ref: str | Path) -> Path:
    candidate = Path(pack_ref)
    if candidate.is_dir():
        return candidate.expanduser().resolve()
    directory = packs_dir() / str(pack_ref)
    if directory.is_dir():
        return directory.resolve()
    alt = PROJECT_ROOT / "packs" / str(pack_ref)
    if alt.is_dir():
        return alt.resolve()
    raise FileNotFoundError(f"pack {pack_ref!r} not found in {packs_dir()}")


def list_packs(packs_dir_override: str | Path | None = None) -> list[dict[str, Any]]:
    directory = Path(packs_dir_override) if packs_dir_override else packs_dir()
    rows: list[dict[str, Any]] = []
    if not directory.is_dir():
        return rows
    for child in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
        if not (child / "manifest.json").is_file():
            continue
        result = verify_pack(child)
        rows.append({
            "id": result.get("pack_id") or child.name,
            "name": result.get("name") or child.name,
            "version": result.get("version") or "",
            "publisher": result.get("publisher") or "",
            "tier": result.get("tier") or "",
            "skills": len(result.get("skills") or []),
            "eval_coverage": (result.get("eval_coverage") or {}).get("coverage"),
            "badge": result.get("badge") or "unknown",
            "verified": bool(result.get("ok")),
            "pack_hash": result.get("pack_hash") or "",
            "pack_dir": result.get("pack_dir") or str(child),
            "issues": result.get("issues") or [],
        })
    return rows


def _target_root(root: str | Path) -> Path:
    return Path(root).expanduser().resolve()


def _load_registry(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    return [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []


def install_pack(
    pack_ref: str | Path,
    root: str | Path,
    *,
    verify: bool = True,
    allow_unsigned: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Install a pack's skills/evals/policies into a catalog root with lockfile provenance."""
    from distr.core.skills.importer import dir_hash

    pack_dir = _resolve_pack(pack_ref)
    verification = verify_pack(pack_dir)
    if verify and not verification.get("ok") and not allow_unsigned:
        return {"ok": False, "error": "pack verification failed", "verification": verification,
                "pack_id": verification.get("pack_id") or pack_dir.name}
    manifest = json.loads((pack_dir / "manifest.json").read_text(encoding="utf-8"))
    pack_id = str(manifest.get("id") or pack_dir.name)
    target = _target_root(root)
    skills_root = target / "skills"
    evals_root = skills_root / "evals"
    registry_path = skills_root / "skills_registry.json"
    lock_path = target / "skills-lock.json"
    rows = _load_registry(registry_path)
    by_id = {str(r.get("id")): r for r in rows}
    lock = {"version": 2, "skills": {}}
    if lock_path.is_file():
        try:
            prior = json.loads(lock_path.read_text(encoding="utf-8"))
            lock["skills"] = dict(prior.get("skills") or {})
        except Exception:
            pass

    installed: list[str] = []
    preserved: list[str] = []
    conflicts: list[str] = []
    for skill_id in manifest.get("skills") or []:
        src = pack_dir / "skills" / skill_id
        dest = skills_root / skill_id
        if dest.is_dir() and dir_hash(dest) != dir_hash(src):
            if force:
                conflicts.append(str(skill_id))
            else:
                preserved.append(str(skill_id))
                continue
        if not dry_run:
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
            if not dest.exists():
                shutil.copytree(src, dest)
        installed.append(str(skill_id))
        eval_src = pack_dir / "evals" / f"{skill_id}.json"
        if eval_src.is_file() and not dry_run:
            evals_root.mkdir(parents=True, exist_ok=True)
            shutil.copy2(eval_src, evals_root / f"{skill_id}.json")
        if not dry_run:
            from distr.core.skills.registry import _frontmatter_fields

            md = src / "SKILL.md"
            name, description = _frontmatter_fields(md.read_text(encoding="utf-8"), skill_id) if md.is_file() else (skill_id, "")
            row = by_id.get(str(skill_id)) or {"id": skill_id, "name": name or skill_id, "path": skill_id,
                                              "editable": True, "tags": []}
            row.update({
                "description": description or str(row.get("description") or ""),
                "name": name or row.get("name") or skill_id,
                "path": skill_id, "source": f"pack:{pack_id}", "category": str(manifest.get("tier") or "pack"),
                "tier": "atomic", "publisher": str(manifest.get("publisher") or "unknown"),
                "version": str(manifest.get("version") or "1.0.0"),
                "source_path": f"skills/{skill_id}/SKILL.md", "hash": dir_hash(dest),
                "autosync_description": False, "tags": sorted(set(row.get("tags") or []) | {"pack", pack_id}),
            })
            rows = [r for r in rows if str(r.get("id")) != str(skill_id)] + [row]
            by_id[str(skill_id)] = row
            lock["skills"][str(skill_id)] = {
                "source": f"pack:{pack_id}", "sourcePath": f"packs/{pack_id}/skills/{skill_id}",
                "version": str(manifest.get("version") or "1.0.0"),
                "computedHash": dir_hash(src), "localHash": dir_hash(dest),
                "pack_hash": verification.get("pack_hash") or manifest.get("pack_hash"),
                "importedAt": _now(), "localOverrides": False,
                "category": str(manifest.get("tier") or "pack"), "tier": "atomic",
                "publisher": str(manifest.get("publisher") or "unknown"),
            }

    policies_installed: list[str] = []
    for policy_name in manifest.get("policies") or []:
        src = pack_dir / "policies" / policy_name
        if src.is_file() and not dry_run:
            dest_dir = target / ".decisions" / "pack-policies" / pack_id
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest_dir / policy_name)
        policies_installed.append(str(policy_name))

    if not dry_run:
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        registry_path.write_text(json.dumps(sorted(rows, key=lambda r: str(r.get("id")).lower()), indent=2,
                                            ensure_ascii=False) + "\n", encoding="utf-8")
        lock_path.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
        summary_path = target / ".decisions" / "packs-installed.json"
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary = {}
        if summary_path.is_file():
            try:
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
            except Exception:
                summary = {}
        summary[pack_id] = {"version": manifest.get("version"), "pack_hash": verification.get("pack_hash"),
                            "skills": installed, "policies": policies_installed, "installed_at": _now(),
                            "badge": verification.get("badge")}
        summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        try:
            from distr.core.trust.receipts import append_receipt

            append_receipt("pack_installed", {"pack_id": pack_id, "root": str(target),
                                              "skills": installed, "version": manifest.get("version"),
                                              "pack_hash": verification.get("pack_hash")})
        except Exception:
            pass
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "pack_id": pack_id,
        "version": manifest.get("version"),
        "root": str(target),
        "installed_skills": installed,
        "preserved_existing": preserved,
        "forced_overwrite": conflicts,
        "policies_installed": policies_installed,
        "verification": {k: verification.get(k) for k in ("ok", "badge", "eval_coverage", "pack_hash", "issues")},
    }


def build_pack(
    out_dir: str | Path,
    *,
    pack_id: str,
    name: str,
    skill_ids: list[str],
    publisher: str = "decisionsai",
    version: str = "1.0.0",
    tier: str = "domain",
    description: str = "",
    skills_source: str | Path | None = None,
    evals_source: str | Path | None = None,
    policies_source: str | Path | None = None,
    sign: bool = True,
) -> dict[str, Any]:
    """Outbound export: build a (signed) pack from catalog skills + their eval cases."""
    src_skills = Path(skills_source) if skills_source else PROJECT_ROOT / "skills"
    src_evals = Path(evals_source) if evals_source else src_skills / "evals"
    directory = Path(out_dir).expanduser().resolve()
    if directory.exists():
        shutil.rmtree(directory)
    (directory / "skills").mkdir(parents=True)
    (directory / "evals").mkdir(parents=True)
    copied: list[str] = []
    for skill_id in skill_ids:
        src = src_skills / skill_id
        if not (src / "SKILL.md").is_file():
            raise FileNotFoundError(f"skill {skill_id!r} not found in {src_skills}")
        shutil.copytree(src, directory / "skills" / skill_id, ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
        copied.append(skill_id)
        eval_file = src_evals / f"{skill_id}.json"
        if eval_file.is_file():
            shutil.copy2(eval_file, directory / "evals" / f"{skill_id}.json")
    if policies_source and Path(policies_source).is_dir():
        (directory / "policies").mkdir(exist_ok=True)
        for policy in sorted(Path(policies_source).glob("*.toml")):
            shutil.copy2(policy, directory / "policies" / policy.name)
    manifest = {
        "schema": PACK_SCHEMA, "id": pack_id, "name": name, "version": version, "publisher": publisher,
        "tier": tier, "description": description, "license": "MIT",
    }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (directory / "README.md").write_text(
        f"# {name} (`{pack_id}`)\n\nVersion {version} · publisher {publisher} · tier {tier}\n\n"
        f"{description}\n\nInstall: `python scripts/decisions_cli.py packs install {pack_id} --root <workspace>`\n",
        encoding="utf-8")
    result = sign_pack(directory) if sign else {"ok": False, "manifest": manifest}
    verification = verify_pack(directory)
    return {"ok": verification.get("ok") if sign else True, "pack_dir": str(directory),
            "verification": verification, "skills": copied,
            "eval_coverage": verification.get("eval_coverage")}


def verify_installed_packs(root: str | Path) -> dict[str, Any]:
    """Verify every pack installed in a catalog root against its installed manifest/lock."""
    target = _target_root(root)
    summary_path = target / ".decisions" / "packs-installed.json"
    if not summary_path.is_file():
        return {"ok": False, "packs": {}, "issues": ["no packs installed"]}
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "packs": {}, "issues": [f"summary unreadable: {exc}"]}
    from distr.core.skills.importer import dir_hash

    lock_path = target / "skills-lock.json"
    lock_skills: dict[str, Any] = {}
    if lock_path.is_file():
        try:
            lock_skills = dict((json.loads(lock_path.read_text(encoding="utf-8")) or {}).get("skills") or {})
        except Exception:
            lock_skills = {}
    packs_result: dict[str, Any] = {}
    issues: list[str] = []
    for pack_id, entry in summary.items():
        pack_issues: list[str] = []
        for skill_id in entry.get("skills") or []:
            dest = target / "skills" / skill_id
            if not (dest / "SKILL.md").is_file():
                pack_issues.append(f"missing skill {skill_id}")
                continue
            lock_entry = lock_skills.get(str(skill_id)) or {}
            expected = str(lock_entry.get("localHash") or lock_entry.get("computedHash") or "")
            if expected and dir_hash(dest) != expected:
                pack_issues.append(f"skill {skill_id} hash differs from lock")
            if lock_entry.get("source") != f"pack:{pack_id}":
                pack_issues.append(f"skill {skill_id} lock provenance mismatch")
        for policy_name in entry.get("policies") or []:
            if not (target / ".decisions" / "pack-policies" / pack_id / policy_name).is_file():
                pack_issues.append(f"missing policy {policy_name}")
        packs_result[str(pack_id)] = {"ok": not pack_issues, "issues": pack_issues,
                                      "version": entry.get("version"), "badge": entry.get("badge")}
        issues.extend(f"{pack_id}: {i}" for i in pack_issues)
    return {"ok": not issues, "root": str(target), "packs": packs_result, "issues": issues}


def catalog_site(out_dir: str | Path, *, packs_dir_override: str | Path | None = None) -> dict[str, Any]:
    """Generate a public static catalog site (HTML + JSON) from pack manifests and the skill registry."""
    from distr.core.skills.federation import federated_catalog, tier_counts

    directory = Path(out_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    packs = list_packs(packs_dir_override)
    catalog = federated_catalog()
    tiers = tier_counts(catalog)
    catalog_json = {
        "generated_at": _now(),
        "catalog": {"skills": len(catalog), "tiers": tiers,
                    "publishers": sorted({str(r.get("publisher") or "unknown") for r in catalog})},
        "packs": [{k: p.get(k) for k in ("id", "name", "version", "publisher", "tier", "skills",
                                         "eval_coverage", "badge", "verified", "pack_hash")} for p in packs],
    }
    (directory / "catalog.json").write_text(json.dumps(catalog_json, indent=2) + "\n", encoding="utf-8")
    rows = "\n".join(
        f"<tr><td><code>{p['id']}</code></td><td>{p['name']}</td><td>{p['version']}</td>"
        f"<td>{p['publisher']}</td><td>{p['tier']}</td><td>{p['skills']}</td>"
        f"<td>{p['eval_coverage']:.0%}</td>"
        f"<td>{'✅ ' + p['badge'] if p['verified'] else '❌ ' + p['badge']}</td>"
        f"<td><code>python scripts/decisions_cli.py packs install {p['id']} --root .</code></td></tr>"
        for p in packs)
    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>DecisionsAI Skill Packs</title>
<style>
body{{font-family:system-ui,sans-serif;background:#0d1642;color:#ececf1;margin:0;padding:32px;font-size:14px}}
.wrap{{max-width:1120px;margin:0 auto}}h1{{font-size:24px;margin:0 0 6px}}
.sub{{color:#a5acc5;margin:0 0 20px}}table{{border-collapse:collapse;width:100%;margin:16px 0}}
th,td{{border:1px solid rgba(255,255,255,.15);padding:7px 9px;text-align:left;font-size:12px}}
th{{background:#1b2140}}code{{font-family:ui-monospace,Menlo,monospace;color:#fb923c}}
.badges{{display:flex;gap:10px;flex-wrap:wrap;margin:12px 0}}
.badge{{background:#1b2140;border:1px solid rgba(255,255,255,.15);border-radius:999px;padding:4px 12px;font-size:12px}}
</style></head><body><div class="wrap">
<h1>DecisionsAI <span style="color:#f97316">Skill Packs</span></h1>
<p class="sub">Signed, hash-locked skill + policy packs with eval coverage. {len(catalog)} catalog skills ·
{len(packs)} published packs · generated {catalog_json['generated_at']}</p>
<div class="badges">{"".join(f'<span class="badge">{k}: {v}</span>' for k, v in sorted(tiers.items()))}</div>
<h2>Published packs</h2>
<table><thead><tr><th>id</th><th>name</th><th>version</th><th>publisher</th><th>tier</th>
<th>skills</th><th>eval coverage</th><th>badge</th><th>install</th></tr></thead><tbody>{rows}</tbody></table>
<p class="sub">Verified badge = valid HMAC signature, file hash match, and 100% eval coverage.
Install wires the pack into a workspace catalog and locks every skill in <code>skills-lock.json</code>.</p>
</div></body></html>
"""
    (directory / "index.html").write_text(html, encoding="utf-8")
    return {"ok": True, "out_dir": str(directory), "html": str(directory / "index.html"),
            "json": str(directory / "catalog.json"), "packs": len(packs), "catalog_skills": len(catalog)}


def install_wizard(
    root: str | Path,
    *,
    harnesses: list[str] | None = None,
    packs: list[str] | None = None,
    home: str | Path | None = None,
    profile: str = "default",
    dry_run: bool = False,
) -> dict[str, Any]:
    """One-command setup: wire harnesses to the substrate + install signed packs, then verify."""
    from distr.core.substrate.install import install_substrate, verify_substrate

    target = _target_root(root)
    harness_list = list(harnesses or ["cursor", "claude-code"])
    pack_list = list(packs or ["media-pack", "cloud-ops-pack"])
    if dry_run:
        substrate = install_substrate(target, harness_list, home=home, profile=profile, dry_run=True)
        pack_plans = []
        for ref in pack_list:
            try:
                pack_dir = _resolve_pack(ref)
                v = verify_pack(pack_dir)
                pack_plans.append({"pack_id": v.get("pack_id") or Path(ref).name, "verified": v.get("ok"),
                                   "skills": v.get("skills"), "eval_coverage": (v.get("eval_coverage") or {}).get("coverage")})
            except Exception as exc:  # noqa: BLE001
                pack_plans.append({"pack": ref, "error": str(exc)})
        return {"ok": True, "dry_run": True, "root": str(target), "harnesses": harness_list, "packs": pack_plans,
                "substrate_plan": substrate.get("plan")}
    substrate = install_substrate(target, harness_list, home=home, profile=profile)
    pack_results = [install_pack(ref, target) for ref in pack_list]
    ok_packs = all(p.get("ok") for p in pack_results)
    verification = verify_substrate(target, home=home)
    packs_check = verify_installed_packs(target)
    result = {
        "dry_run": False,
        "root": str(target),
        "harnesses_wired": sorted((substrate.get("harnesses") or {}).keys()),
        "harness_count": substrate.get("harness_count"),
        "substrate_verified": verification.get("ok"),
        "packs_installed": [p.get("pack_id") for p in pack_results if p.get("ok")],
        "packs": [{"pack_id": p.get("pack_id"), "ok": p.get("ok"),
                   "skills": p.get("installed_skills"), "preserved": p.get("preserved_existing")}
                  for p in pack_results],
        "packs_verified": packs_check.get("ok"),
    }
    result["ok"] = bool(verification.get("ok") and ok_packs and packs_check.get("ok"))
    return result
