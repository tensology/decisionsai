"""Shared runtime helpers and monkeypatch-safe lookups for kanban routes."""
from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import sys
import time
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from distr.core.db import get_session as _default_get_session
from distr.core.db.kanban import KanbanTicketFile
from distr.core.integrations.telegram.utils import relay_internal_token
from distr.core.paths import DB_DIR

logger = logging.getLogger("distr.gui.web.routes.kanban")

KANBAN_UPLOADS_DIR = os.path.join(DB_DIR, "kanban_uploads")


def kanban_mod():
    return sys.modules.get("distr.gui.web.routes.kanban")


def kanban_attr(name: str, default):
    mod = kanban_mod()
    return getattr(mod, name, default) if mod is not None else default


def get_session():
    return kanban_attr("get_session", _default_get_session)()


def ticket_file_payload(ticket_id: int, file_record: KanbanTicketFile) -> dict:
    """Browser-safe ticket attachment payload with a stable view URL."""
    return {
        "id": file_record.id,
        "filename": file_record.filename,
        "description": file_record.description or "",
        "url": f"/api/tickets/tickets/{int(ticket_id)}/files/{int(file_record.id)}/content",
    }


def yaml_scalar(s: str) -> str:
    """YAML front-matter safe string (JSON double-quoted string is valid YAML 1.2)."""
    return json.dumps(s if s is not None else "", ensure_ascii=False)


def relay_auth_headers(payload: str = ""):
    token = relay_internal_token()
    if token:
        return {"X-Relay-Internal-Token": token}
    return {}


def device_identity_path() -> Path:
    return Path(DB_DIR) / "device_identity.json"


def load_or_create_device_identity():
    p = device_identity_path()
    if p.exists():
        try:
            obj = json.loads(p.read_text())
            if obj.get("device_id") and obj.get("private_key"):
                return obj
        except Exception:
            pass
    priv = Ed25519PrivateKey.generate()
    priv_raw = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    device = {
        "device_id": f"dev-{int(time.time())}-{secrets.token_hex(8)}",
        "private_key": base64.b64encode(priv_raw).decode(),
    }
    p.write_text(json.dumps(device))
    return device
