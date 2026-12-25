"""M8 tests: signed packs, verification, install lockfile + doctor, pack evals, wizard, site."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy_state.json"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))
    monkeypatch.setenv("DECISIONS_MCP_FETCH_DIR", str(tmp_path / "fetch"))
    monkeypatch.delenv("DECISIONS_SKILLS_FTS", raising=False)
    monkeypatch.delenv("DECISIONS_PACKS_DIR", raising=False)
    return tmp_path


def test_repo_packs_signed_verified_with_eval_coverage(tmp_path):
    from distr.core.packs.pack import list_packs, verify_pack

    packs = list_packs()
    assert [p["id"] for p in packs] == ["cloud-ops-pack", "compliance-pack", "media-pack"]
    for pack in packs:
        assert pack["verified"] is True, pack["issues"]
        assert pack["badge"] == "verified"
        assert pack["eval_coverage"] == 1.0
        assert pack["skills"] == 2 and pack["publisher"] == "decisionsai" and pack["version"] == "1.0.0"
        assert len(pack["pack_hash"]) == 64
    media = verify_pack(ROOT / "packs" / "media-pack")
    assert media["ok"] is True and media["signed_at"] and media["signature_fingerprint"]

    # tampering with a skill file fails closed (hash + signature)
    copy = tmp_path / "media-tampered"
    shutil.copytree(ROOT / "packs" / "media-pack", copy)
    skill_file = copy / "skills" / "media-cutroom-storyboard" / "SKILL.md"
    skill_file.write_text(skill_file.read_text(encoding="utf-8") + "\nTampered.\n", encoding="utf-8")
    tampered = verify_pack(copy)
    assert tampered["ok"] is False and tampered["badge"] == "unsigned"
    assert any("pack_hash mismatch" in issue for issue in tampered["issues"])

    # tampering with a manifest field invalidates the signature
    copy2 = tmp_path / "media-manifest-tampered"
    shutil.copytree(ROOT / "packs" / "media-pack", copy2)
    manifest = json.loads((copy2 / "manifest.json").read_text(encoding="utf-8"))
    manifest["publisher"] = "impostor"
    (copy2 / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    bad = verify_pack(copy2)
    assert bad["ok"] is False and any("signature" in i or "public key" in i for i in bad["issues"])

    # unsigned pack gets an unsigned badge
    copy3 = tmp_path / "media-unsigned"
    shutil.copytree(ROOT / "packs" / "media-pack", copy3)
    manifest3 = json.loads((copy3 / "manifest.json").read_text(encoding="utf-8"))
    manifest3.pop("signature", None)
    (copy3 / "manifest.json").write_text(json.dumps(manifest3, indent=2), encoding="utf-8")
    assert "pack is unsigned" in verify_pack(copy3)["issues"]


def test_install_pack_locks_skills_evals_policies_and_doctor_verifies(tmp_path):
    from distr.core.cli import run
    from distr.core.packs.pack import install_pack, verify_installed_packs

    root = tmp_path / "workspace"
    root.mkdir()
    result = install_pack("media-pack", root)
    assert result["ok"] is True
    assert sorted(result["installed_skills"]) == ["media-audio-loudness-check", "media-cutroom-storyboard"]
    assert result["verification"]["badge"] == "verified"
    for skill in result["installed_skills"]:
        assert (root / "skills" / skill / "SKILL.md").is_file()
        assert (root / "skills" / "evals" / f"{skill}.json").is_file()
    rows = {r["id"]: r for r in json.loads((root / "skills" / "skills_registry.json").read_text(encoding="utf-8"))}
    for skill in result["installed_skills"]:
        assert rows[skill]["source"] == "pack:media-pack" and rows[skill]["hash"]
    lock = json.loads((root / "skills-lock.json").read_text(encoding="utf-8"))
    entry = lock["skills"]["media-cutroom-storyboard"]
    assert entry["source"] == "pack:media-pack" and entry["pack_hash"] == result["verification"]["pack_hash"]

    compliance = install_pack("compliance-pack", root)
    assert compliance["ok"] is True
    assert compliance["policies_installed"] == ["compliance-pack.toml"]
    assert (root / ".decisions" / "pack-policies" / "compliance-pack" / "compliance-pack.toml").is_file()

    assert verify_installed_packs(root)["ok"] is True
    payload, code = run(["skills", "doctor", "--verify-pack", "--root", str(root), "--json"])
    assert code == 0 and payload["packs"]["ok"] is True
    assert payload["packs"]["packs"]["media-pack"]["ok"] is True

    # tampering with an installed skill fails the doctor check
    target = root / "skills" / "media-cutroom-storyboard" / "SKILL.md"
    original = target.read_text(encoding="utf-8")
    target.write_text(original + "\ntampered\n", encoding="utf-8")
    payload2, code2 = run(["skills", "doctor", "--verify-pack", "--root", str(root), "--json"])
    assert code2 == 1 and payload2["packs"]["ok"] is False
    assert any("hash differs" in i for i in payload2["packs"]["issues"])
    target.write_text(original, encoding="utf-8")
    assert verify_installed_packs(root)["ok"] is True


def test_install_preserves_existing_skill_unless_force_and_rejects_tampered_pack(tmp_path):
    from distr.core.packs.pack import install_pack, verify_installed_packs
    from distr.core.skills.importer import dir_hash

    root = tmp_path / "workspace"
    existing = root / "skills" / "media-cutroom-storyboard"
    existing.mkdir(parents=True)
    (existing / "SKILL.md").write_text(
        "---\nname: media-cutroom-storyboard\ndescription: Local custom storyboard skill.\n---\n# Custom\n",
        encoding="utf-8")
    (root / "skills" / "skills_registry.json").write_text(json.dumps([{
        "id": "media-cutroom-storyboard", "name": "media-cutroom-storyboard",
        "description": "Local custom storyboard skill.", "path": "media-cutroom-storyboard",
        "source": "local", "editable": True, "tags": ["local"],
    }]), encoding="utf-8")
    local_hash = dir_hash(existing)
    result = install_pack("media-pack", root)
    assert result["ok"] is True
    assert result["preserved_existing"] == ["media-cutroom-storyboard"]
    assert result["installed_skills"] == ["media-audio-loudness-check"]
    assert dir_hash(existing) == local_hash, "existing local skill must not be clobbered"

    forced = install_pack("media-pack", root, force=True)
    assert forced["ok"] is True
    assert forced["forced_overwrite"] == ["media-cutroom-storyboard"]
    assert dir_hash(existing) != local_hash and "Cutroom" in (existing / "SKILL.md").read_text(encoding="utf-8")

    # tampered pack rejected by default, allowed only with explicit allow_unsigned
    bad_pack = tmp_path / "media-tampered"
    shutil.copytree(ROOT / "packs" / "media-pack", bad_pack)
    f = bad_pack / "evals" / "media-cutroom-storyboard.json"
    f.write_text(f.read_text(encoding="utf-8") + " ", encoding="utf-8")
    rejected = install_pack(bad_pack, tmp_path / "reject-ws")
    assert rejected["ok"] is False and rejected["error"] == "pack verification failed"
    allowed = install_pack(bad_pack, tmp_path / "allow-ws", allow_unsigned=True)
    assert allowed["ok"] is True


def test_installed_pack_evals_pass_through_router(tmp_path):
    from distr.core.packs.pack import install_pack
    from distr.core.skills.evals import evaluate_case
    from distr.core.workflow.skill_factory import skill_workspace

    root = tmp_path / "ws"
    root.mkdir()
    install_pack("media-pack", root)
    install_pack("cloud-ops-pack", root)
    with skill_workspace(root):
        checked = 0
        for eval_file in sorted((root / "skills" / "evals").glob("*.json")):
            case = json.loads(eval_file.read_text(encoding="utf-8"))
            results = evaluate_case(case)
            assert results and all(r.passed for r in results), (eval_file.name, [(r.kind, r.passed, r.top) for r in results])
            checked += len(results)
        assert checked == 12  # 4 skills × (1 positive + 2 negatives)


def test_build_outbound_pack_from_catalog_and_install(tmp_path, monkeypatch):
    from distr.core.packs.pack import build_pack, install_pack, verify_installed_packs, verify_pack
    from distr.core.skills.evals import evaluate_case
    from distr.core.workflow.skill_factory import skill_workspace

    monkeypatch.setenv("DECISIONS_PACK_KEYS_DIR", str(tmp_path / "keys"))
    monkeypatch.setenv("DECISIONS_PACK_PUBLIC_KEYS_DIR", str(tmp_path / "pub"))
    out = tmp_path / "decisions-runtime-pack"
    built = build_pack(out, pack_id="decisions-runtime-pack", name="DecisionsAI Runtime Pack",
                       skill_ids=["decisions-codegraph", "decisions-drift-report"],
                       description="Code graph and drift report skills exported from the DecisionsAI catalog.",
                       tier="harness")
    assert built["ok"] is True and built["skills"] == ["decisions-codegraph", "decisions-drift-report"]
    assert built["eval_coverage"]["coverage"] == 1.0
    assert verify_pack(out)["badge"] == "verified"

    ws = tmp_path / "runtime-ws"
    ws.mkdir()
    installed = install_pack(out, ws)
    assert installed["ok"] is True and verify_installed_packs(ws)["ok"] is True
    with skill_workspace(ws):
        for eval_file in sorted((ws / "skills" / "evals").glob("*.json")):
            case = json.loads(eval_file.read_text(encoding="utf-8"))
            results = evaluate_case(case)
            assert results and all(r.passed for r in results), eval_file.name


def test_catalog_site_and_setup_wizard_and_cli(tmp_path):
    from distr.core.cli import run
    from distr.core.packs.pack import catalog_site, install_wizard

    site = catalog_site(tmp_path / "site")
    assert site["ok"] is True and site["packs"] == 3
    html = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    assert "DecisionsAI" in html and "media-pack" in html and "verified" in html
    assert "packs install media-pack" in html
    catalog = json.loads((tmp_path / "site" / "catalog.json").read_text(encoding="utf-8"))
    assert len(catalog["packs"]) == 3 and all(p["verified"] for p in catalog["packs"])
    assert catalog["catalog"]["skills"] >= 250

    root = tmp_path / "wiz-root"
    home = tmp_path / "wiz-home"
    dry = install_wizard(root, harnesses=["cursor", "claude-code"], packs=["media-pack", "cloud-ops-pack"],
                         home=home, dry_run=True)
    assert dry["dry_run"] is True and len(dry["substrate_plan"]) == 2 and len(dry["packs"]) == 2
    assert not root.exists() and not home.exists()

    wizard = install_wizard(root, harnesses=["cursor", "claude-code"],
                            packs=["media-pack", "cloud-ops-pack"], home=home)
    assert wizard["ok"] is True and wizard["harness_count"] == 2
    assert wizard["substrate_verified"] is True and wizard["packs_verified"] is True
    assert wizard["packs_installed"] == ["media-pack", "cloud-ops-pack"]
    assert (root / ".cursor" / "mcp.json").is_file() and (root / ".mcp.json").is_file()
    assert (root / "skills" / "media-cutroom-storyboard" / "SKILL.md").is_file()

    payload, code = run(["packs", "list", "--json"])
    assert code == 0 and payload["count"] == 3
    payload, code = run(["packs", "verify", "media-pack", "--json"])
    assert code == 0 and payload["ok"] is True and payload["badge"] == "verified"
    payload, code = run(["packs", "install", "media-pack", "--root", str(tmp_path / "dry-ws"), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and not (tmp_path / "dry-ws").exists()
    payload, code = run(["packs", "site", "--out", str(tmp_path / "site2"), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and not (tmp_path / "site2").exists()
    payload, code = run(["packs", "doctor", "--root", str(root), "--json"])
    assert code == 0 and payload["ok"] is True
    payload, code = run(["setup", "run", "--root", str(tmp_path / "setup-dry"), "--home", str(tmp_path / "setup-home"),
                         "--harnesses", "cursor,claude-code", "--packs", "media-pack", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and not (tmp_path / "setup-dry").exists()


def test_pack_keygen_cli_and_isolated_public_key_dir(tmp_path, monkeypatch):
    from distr.core.cli import run
    from distr.core.packs.pack import keygen, sign_pack, verify_pack

    keys_dir = tmp_path / "pubkeys"
    priv_dir = tmp_path / "privkeys"
    monkeypatch.setenv("DECISIONS_PACK_PUBLIC_KEYS_DIR", str(keys_dir))
    monkeypatch.setenv("DECISIONS_PACK_KEYS_DIR", str(priv_dir))
    payload, code = run(["packs", "keygen", "--publisher", "acme", "--json"])
    assert code == 0 and payload["created"] is True
    assert (keys_dir / "acme.pub").is_file() and (priv_dir / "acme.key").is_file()
    assert payload["fingerprint"]

    pack = tmp_path / "acme-pack"
    shutil.copytree(ROOT / "packs" / "media-pack", pack)
    manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    manifest["publisher"] = "acme"
    manifest["id"] = "acme-pack"
    (pack / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    signed = sign_pack(pack, publisher="acme")
    verified = verify_pack(pack)
    assert verified["ok"] is True and verified["badge"] == "verified"
    assert verified["signature_fingerprint"] == signed["manifest"]["signing_key_fingerprint"]

    payload, code = run(["packs", "keygen", "--publisher", "probe", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and not (keys_dir / "probe.pub").exists()
