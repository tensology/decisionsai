"""Signed, opt-in experience-library bundles for team/remote sync.

Envelope signs the canonical JSON payload with the publisher's Ed25519 key (same custody as packs;
file keys via DECISIONS_PACK_KEYS_DIR / public keys via DECISIONS_PACK_PUBLIC_KEYS_DIR, or Keychain).
Verification fails closed on tamper or unknown/missing public key.
"""

from __future__ import annotations

import base64
import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any


def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def export_signed_library(root: str | Path, out: str | Path, *, publisher: str = "decisionsai",
                          domain: str | None = None) -> dict[str, Any]:
    from distr.core.harness.library import Library
    from distr.core.packs import keycustody, pack as pack_mod

    base = Path(root)
    domains = [domain] if domain else sorted(p.name for p in base.iterdir() if p.is_dir()) if base.is_dir() else []
    payload = {"schema": 1, "domains": {}}
    for d in domains:
        lib = Library(base, d)
        entries = []
        for name in lib.entries():
            ed = lib.dir / "harnesses" / name
            try:
                tree = json.loads((ed / "harness.json").read_text(encoding="utf-8"))
            except Exception:
                continue
            exp = (ed / "EXPERIENCE.md").read_text(encoding="utf-8") if (ed / "EXPERIENCE.md").is_file() else ""
            entries.append({"name": name, "tree": tree, "experience_md": exp,
                            "manifest": lib._read_manifest(name)})
        payload["domains"][d] = {"schema": 1, "domain": d, "entries": entries}
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv_path = pack_mod._priv_key_path(publisher)
    seed_b64 = keycustody.load_private_seed(publisher, file_path=priv_path)
    if not seed_b64:
        info = pack_mod.keygen(publisher)
        seed_b64 = keycustody.load_private_seed(publisher, file_path=priv_path)
        if not seed_b64:
            raise RuntimeError(f"no private key for publisher {publisher!r}")
    private = Ed25519PrivateKey.from_private_bytes(base64.b64decode(seed_b64))
    pub_bytes = private.public_key().public_bytes(serialization.Encoding.Raw,
                                                  serialization.PublicFormat.Raw)
    fingerprint = hashlib.sha256(pub_bytes).hexdigest()[:16]
    signature = base64.b64encode(private.sign(_canonical(payload))).decode("ascii")
    bundle = {"schema": 1, "kind": "harness_library_bundle", "publisher": publisher,
              "fingerprint": fingerprint, "payload": payload, "signature": signature,
              "signature_scheme": "ed25519"}
    target = Path(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(bundle, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    return {"ok": True, "out": str(target), "publisher": publisher, "fingerprint": fingerprint,
            "domains": domains, "entries": sum(len(v.get("entries") or [])
                                               for v in payload["domains"].values())}


def verify_signed_bundle(path: str | Path) -> dict[str, Any]:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from distr.core.packs import keycustody, pack as pack_mod

    src = Path(path)
    try:
        bundle = json.loads(src.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "issues": [f"bundle unreadable: {exc}"]}
    issues: list[str] = []
    publisher = str(bundle.get("publisher") or "")
    payload = bundle.get("payload")
    signature = bundle.get("signature")
    pub_path = pack_mod._pub_key_path(publisher)
    if not pub_path.is_file():
        issues.append(f"no publisher public key for {publisher!r}")
    elif not isinstance(payload, dict) or not signature:
        issues.append("bundle payload/signature missing")
    else:
        try:
            pub = Ed25519PublicKey.from_public_bytes(pack_mod._raw_public_bytes(pub_path))
            pub.verify(base64.b64decode(signature), _canonical(payload))
            pub_fp = hashlib.sha256(pack_mod._raw_public_bytes(pub_path)).hexdigest()[:16]
            if bundle.get("fingerprint") and bundle["fingerprint"] != pub_fp:
                issues.append("fingerprint mismatch")
            if keycustody.is_revoked(pub_fp):
                issues.append(f"publisher key revoked: {pub_fp}")
        except InvalidSignature:
            issues.append("signature invalid (bundle tampered or wrong key)")
        except Exception as exc:  # noqa: BLE001
            issues.append(f"verification error: {exc}")
    return {"ok": not issues, "issues": issues, "publisher": publisher,
            "fingerprint": bundle.get("fingerprint"),
            "domains": sorted((payload or {}).get("domains", {}).keys()) if isinstance(payload, dict) else []}


def merge_signed_bundle(path: str | Path, dest_root: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    from distr.core.harness.library import merge_library

    verified = verify_signed_bundle(path)
    if not verified.get("ok"):
        raise ValueError("signed library verification failed: " + "; ".join(verified.get("issues") or []))
    bundle = json.loads(Path(path).read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="library-signed-") as tmp:
        payload_path = Path(tmp) / "payload.json"
        payload_path.write_text(json.dumps(bundle["payload"]), encoding="utf-8")
        merged = merge_library(payload_path, dest_root, dry_run=dry_run)
    merged["verified"] = True
    merged["publisher"] = verified.get("publisher")
    merged["fingerprint"] = verified.get("fingerprint")
    return merged
