"""Verify the evidence attached to a locally measured Pencil revision."""
import hashlib
import json
from pathlib import Path


def evidence_dir(workspace_id, screen_id, digest):
    return Path.home() / ".decisions/evidence/scene-comparison" / str(workspace_id) / screen_id / digest


def check_comparison(workspace_id, screen_id, digest, viewport, state):
    folder = evidence_dir(workspace_id, screen_id, digest)
    try:
        record = json.loads((folder / "verification.json").read_text())[f"{state}-{viewport}"]
        for kind in ("original", "built"):
            image = folder / kind / f"{state}-{viewport}.png"
            if hashlib.sha256(image.read_bytes()).hexdigest() != record[kind]:
                return "Capture changed or is stale"
    except (OSError, KeyError, ValueError, TypeError):
        return "Matching capture or verified revision unavailable"
    return "" if record.get("passed") is True else "Visual verification failed"
