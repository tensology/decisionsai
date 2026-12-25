"""P17 tests: Keychain key custody/rotation, corpus retention, schedules, signed library, DHB site."""

from __future__ import annotations

import base64
import gzip
import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _fake_security(tmp_path: Path) -> Path:
    """A file-backed stub of macOS `security` generic-password commands."""
    state = tmp_path / "keychain-state.json"
    script = tmp_path / "security"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys, pathlib\n"
        f"state = pathlib.Path({str(state)!r})\n"
        "args = sys.argv[1:]\n"
        "cmd = args[0] if args else ''\n"
        "data = json.loads(state.read_text()) if state.is_file() else {}\n"
        "def opt(name):\n"
        "    return args[args.index(name)+1] if name in args else ''\n"
        "if cmd == 'add-generic-password':\n"
        "    data[opt('-a')] = opt('-w'); state.write_text(json.dumps(data)); sys.exit(0)\n"
        "if cmd == 'find-generic-password':\n"
        "    v = data.get(opt('-a'))\n"
        "    if v is None: sys.exit(44)\n"
        "    print(v); sys.exit(0)\n"
        "if cmd == 'delete-generic-password':\n"
        "    data.pop(opt('-a'), None); state.write_text(json.dumps(data)); sys.exit(0)\n"
        "sys.exit(1)\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def test_keychain_backend_keygen_sign_verify_rotate(tmp_path, monkeypatch):
    from distr.core.packs import keycustody
    from distr.core.packs.pack import keygen, rotate_publisher_key, sign_pack, verify_pack

    security = _fake_security(tmp_path)
    monkeypatch.setenv("DECISIONS_KEYCHAIN_BIN", str(security))
    monkeypatch.setenv("DECISIONS_PACK_KEYSTORE", "keychain")
    monkeypatch.setenv("DECISIONS_PACK_PUBLIC_KEYS_DIR", str(tmp_path / "pub"))
    monkeypatch.setenv("DECISIONS_PACKS_DIR", str(tmp_path / "packs"))
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    assert keycustody.backend() == "keychain"
    info = keygen("kc-test")
    assert info["created"] is True and info["backend"] == "keychain"
    assert info["private_key_path"].startswith("keychain:")
    assert (tmp_path / "pub" / "kc-test.pub").is_file()
    assert not (tmp_path / "packs" / ".keys" / "kc-test.key").exists()
    # secret is stored through the keychain stub, not on disk as a plain key file
    assert json.loads((tmp_path / "keychain-state.json").read_text()).get("kc-test")

    pack = tmp_path / "pack"
    shutil.copytree(ROOT / "packs" / "media-pack", pack)
    manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    manifest["publisher"] = "kc-test"
    manifest["id"] = "kc-pack"
    (pack / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    sign_pack(pack, publisher="kc-test", receipt=False)
    verified = verify_pack(pack)
    assert verified["ok"] is True and verified["badge"] == "verified"
    old_fp = info["fingerprint"]

    rotated = rotate_publisher_key("kc-test")
    assert rotated["old_fingerprint"] == old_fp
    assert rotated["new_fingerprint"] != old_fp and rotated["backend"] == "keychain"
    assert rotated["revoked_path"] and Path(rotated["revoked_path"]).is_file()
    assert keycustody.is_revoked(old_fp)
    old_check = verify_pack(pack)
    assert old_check["ok"] is False
    assert any("signature invalid" in i or "revoked" in i for i in old_check["issues"])
    # re-sign with rotated key → verifies again under the new key fingerprint
    sign_pack(pack, publisher="kc-test", receipt=False)
    new_check = verify_pack(pack)
    assert new_check["ok"] is True
    assert new_check.get("signature_fingerprint") == rotated["new_fingerprint"]
    # explicit keys dir implies file backend
    monkeypatch.setenv("DECISIONS_PACK_KEYS_DIR", str(tmp_path / "filekeys"))
    monkeypatch.delenv("DECISIONS_PACK_KEYSTORE", raising=False)
    assert keycustody.backend() == "file"


def test_corpus_retention_privacy_scale_and_backup(tmp_path, monkeypatch):
    from distr.core.judgment import retention

    jdir = tmp_path / "judgment"
    jdir.mkdir()
    monkeypatch.setenv("DECISIONS_JUDGMENT_DIR", str(jdir))
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 12, 25, tzinfo=timezone.utc)
    rows = []
    for i in range(3):
        rows.append({"schema": 1, "record_id": f"old-{i}", "created_at": (now - timedelta(days=40)).isoformat(),
                     "kind": "skill_route", "context_digest": f"d-old-{i}", "features": {},
                     "decision": "x", "evidence": {}, "outcome": "gold_label", "model": "local",
                     "cost_usd": 0.0, "consent": "local_only"})
    for i in range(4):
        rows.append({"schema": 1, "record_id": f"new-{i}", "created_at": (now - timedelta(days=2)).isoformat(),
                     "kind": "skill_route", "context_digest": f"d-new-{i}", "features": {},
                     "decision": "x", "evidence": {}, "outcome": "gold_label", "model": "local",
                     "cost_usd": 0.0, "consent": "local_only"})
    (jdir / "corpus.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    rep = retention.retention_report(days=30, max_records=3, now=now)
    assert rep["records"] == 7 and rep["expired"] == 3 and rep["kept"] == 3
    assert rep["over_cap"] == 1 and rep["would_remove"] == 4
    assert rep["scale"]["target_records"] == 10000 and rep["scale"]["target_days"] == 30
    before = (jdir / "corpus.jsonl").read_text(encoding="utf-8")
    dry = retention.apply_retention(days=30, max_records=3, dry_run=True, now=now)
    assert dry["dry_run"] is True and dry["applied"] is False
    assert (jdir / "corpus.jsonl").read_text(encoding="utf-8") == before
    backup_dry = retention.backup_corpus(tmp_path / "backup.jsonl.gz", dry_run=True)
    assert backup_dry["dry_run"] is True and not (tmp_path / "backup.jsonl.gz").exists()
    backup = retention.backup_corpus(tmp_path / "backup.jsonl.gz")
    assert backup["ok"] and (tmp_path / "backup.jsonl.gz").is_file()
    assert gzip.decompress((tmp_path / "backup.jsonl.gz").read_bytes()).decode().strip()
    applied = retention.apply_retention(days=30, max_records=3, dry_run=False, now=now)
    assert applied["applied"] is True and applied["kept"] == 3 and applied["removed"] == 4
    kept = [json.loads(l) for l in (jdir / "corpus.jsonl").read_text(encoding="utf-8").splitlines() if l]
    assert len(kept) == 3 and all(r["record_id"].startswith("new-") for r in kept)
    audit = retention.privacy_audit()
    assert audit["ok"] is True and audit["records_checked"] == 3
    # privacy audit catches a secret if one is ever written into the corpus
    with (jdir / "corpus.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({**rows[-1], "record_id": "leak", "decision": "sk-abcdefghijklmnop"}) + "\n")
    assert retention.privacy_audit()["ok"] is False


def test_schedule_units_no_write_then_explicit_write_and_health(tmp_path):
    from distr.core.ops.continuous import (install_schedule, ops_health, ops_status,
                                           schedule_systemd_units, schedule_weekly_cycle_plist)

    root = tmp_path / "repo"
    root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    for spec in (install_schedule(root, home=home, write=False),
                 install_schedule(root, home=home, write=False, weekly_cycle=True, systemd=True)):
        assert spec["installed"] is False
        assert spec.get("weekly_cycle", {}).get("installed") is False
        assert spec.get("systemd_written") == []
    assert not (home / "Library" / "LaunchAgents").exists()
    assert not (root / ".decisions" / "ops" / "systemd").exists()
    weekly_preview = schedule_weekly_cycle_plist(root)
    assert weekly_preview["label"] == "com.decisionsai.weekly-cycle"
    units_preview = schedule_systemd_units(root)
    assert set(units_preview) == {"decisionsai-ops.service", "decisionsai-ops.timer",
                                  "decisionsai-cycle.timer"}

    written = install_schedule(root, home=home, write=True, weekly_cycle=True, systemd=True)
    assert written["installed"] is True and written["weekly_cycle"]["installed"] is True
    assert Path(written["plist_path"]).is_file()
    assert Path(written["weekly_cycle_path"]).is_file()
    assert set(written["systemd_written"]) == set(units_preview)
    assert (root / ".decisions" / "ops" / "systemd" / "decisionsai-ops.timer").is_file()
    status = ops_status(root, home=home)
    assert status["health"]["schedule_installed"] is True
    health = ops_health(root, home=home)
    assert health["checks"]["schedule_installed"] is True
    assert "nightly_evidence_present" in health["checks"]


def test_signed_library_bundle_export_verify_tamper_merge(tmp_path, monkeypatch):
    from distr.core.harness.library import Library
    from distr.core.harness.library_sync import (export_signed_library, merge_signed_bundle,
                                                 verify_signed_bundle)
    from distr.core.harness.tree import DEFAULT_TREE

    monkeypatch.setenv("DECISIONS_PACK_KEYS_DIR", str(tmp_path / "keys"))
    monkeypatch.setenv("DECISIONS_PACK_PUBLIC_KEYS_DIR", str(tmp_path / "pub"))
    monkeypatch.setenv("DECISIONS_PACKS_DIR", str(tmp_path / "packs"))
    monkeypatch.delenv("DECISIONS_PACK_KEYSTORE", raising=False)
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    src = tmp_path / "src"
    lib = Library(src, "code-review")
    lib.add("task-a", DEFAULT_TREE, why="contrast", label="parallel-k1", run_id="r1",
            lesson={"cue": "typo tokens", "lesson": "normalize queries",
                    "evidence": "base_ok=False final_ok=True", "confidence": "high"})
    bundle = tmp_path / "bundle.json"
    exported = export_signed_library(src, bundle, publisher="team-pub")
    assert exported["entries"] == 1 and bundle.is_file()
    verified = verify_signed_bundle(bundle)
    assert verified["ok"] is True and verified["publisher"] == "team-pub"
    dest = tmp_path / "dest"
    merged = merge_signed_bundle(bundle, dest)
    assert merged["added"] == 1 and merged["verified"] is True
    assert Library(dest, "code-review").entries() == ["task-a"]
    tampered = json.loads(bundle.read_text(encoding="utf-8"))
    tampered["payload"]["domains"]["code-review"]["entries"][0]["experience_md"] += "\nevil\n"
    bad_path = tmp_path / "tampered.json"
    bad_path.write_text(json.dumps(tampered), encoding="utf-8")
    assert verify_signed_bundle(bad_path)["ok"] is False
    import pytest

    with pytest.raises(ValueError, match="signed library verification failed"):
        merge_signed_bundle(bad_path, tmp_path / "dest2")
    assert not (tmp_path / "dest2").exists()


def test_dhb_leaderboard_site_export(tmp_path):
    from distr.core.evals.dhb import export_leaderboard_site

    out = tmp_path / "site"
    result = export_leaderboard_site(out)
    assert result["ok"] is True and Path(result["html"]).is_file() and Path(result["json"]).is_file()
    payload = json.loads(Path(result["json"]).read_text(encoding="utf-8"))
    assert payload["benchmark"] == "dhb" and payload["rows"]
    assert "recursion_mode" in payload["rows"][0]
    html = Path(result["html"]).read_text(encoding="utf-8")
    assert "recursion" in html.lower()
