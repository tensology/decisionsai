"""Silent zero-knowledge E2EE session manager for the Remote WebSocket fallback.

Uses ECDH P-256 + HKDF-SHA256 + AES-256-GCM to match browser WebCrypto
(``remoteE2ee.js``) with zero interactive prompts or third-party JS crypto.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import threading
from typing import Any, Optional

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

HKDF_INFO = b"decisions-remote-e2ee-v1"
HKDF_SALT = bytes(32)


class RemoteE2EESession:
    """Thread-safe ephemeral ECDH P-256 + AES-256-GCM session for one paired Remote."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sid: Optional[str] = None
        self._aesgcm: Optional[AESGCM] = None

    def is_ready(self) -> bool:
        with self._lock:
            return self._sid is not None and self._aesgcm is not None

    def session_id(self) -> Optional[str]:
        with self._lock:
            return self._sid

    def reset(self) -> None:
        with self._lock:
            self._sid = None
            self._aesgcm = None

    def handle_hello(self, client_pub_b64: str, curve: str = "P-256") -> dict[str, Any]:
        """Complete ECDH P-256 handshake and return ``{sid, desktop_pub_b64, curve}``."""
        if str(curve or "P-256").upper() != "P-256":
            raise ValueError(f"Unsupported E2EE curve: {curve}")
        raw_client_pub = base64.b64decode(str(client_pub_b64 or ""))
        client_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw_client_pub)

        desktop_priv = ec.generate_private_key(ec.SECP256R1())
        shared_secret = desktop_priv.exchange(ec.ECDH(), client_pub)
        key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=HKDF_SALT,
            info=HKDF_INFO,
        ).derive(shared_secret)

        desktop_pub_raw = desktop_priv.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
        sid = f"e2ee_{secrets.token_hex(12)}"
        with self._lock:
            self._sid = sid
            self._aesgcm = AESGCM(key)

        return {
            "success": True,
            "sid": sid,
            "curve": "P-256",
            "desktop_pub_b64": base64.b64encode(desktop_pub_raw).decode("ascii"),
        }

    def encrypt(self, payload: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Wrap a JSON-serializable payload in an opaque ``e2ee_envelope``."""
        with self._lock:
            sid = self._sid
            aesgcm = self._aesgcm
        if not sid or aesgcm is None:
            return None
        iv = os.urandom(12)
        plaintext = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ct = aesgcm.encrypt(iv, plaintext, None)
        return {
            "type": "e2ee_envelope",
            "sid": sid,
            "iv": base64.b64encode(iv).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii"),
        }

    def decrypt(self, envelope: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Decrypt an ``e2ee_envelope`` and return the inner dict, or None on failure."""
        if not isinstance(envelope, dict):
            return None
        with self._lock:
            sid = self._sid
            aesgcm = self._aesgcm
        if not sid or aesgcm is None or envelope.get("sid") != sid:
            return None
        try:
            iv = base64.b64decode(str(envelope.get("iv") or ""))
            ct = base64.b64decode(str(envelope.get("ct") or ""))
            plain = aesgcm.decrypt(iv, ct, None)
            decoded = json.loads(plain.decode("utf-8"))
            return decoded if isinstance(decoded, dict) else None
        except Exception:
            return None
