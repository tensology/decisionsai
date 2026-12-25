"""Phase 3 Trust Kernel v2 — propose-and-confirm tokens, mutation paths, receipts chain."""

from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _trust_env(tmp_path, monkeypatch):
    trust = tmp_path / "trust"
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(trust))
    monkeypatch.setenv("DECISIONS_PROPOSE_CONFIRM_PATH", str(trust / "propose_confirm.json"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "no-policy-state.json"))
    monkeypatch.delenv("DECISIONS_PROPOSE_CONFIRM", raising=False)
    monkeypatch.delenv("DECISIONS_LEGACY_APPROVAL", raising=False)
    monkeypatch.setenv("DECISIONS_SESSION_ID", "sess-test")
    return tmp_path


# ------------------------------------------------------------------ checksum primitives


def test_serialization_is_unambiguous_and_stable():
    from distr.core.trust.propose_confirm import (
        args_hash,
        compute_checksum,
        serialize_operation_for_checksum,
        ChangeItem,
    )

    left = serialize_operation_for_checksum({"a": "bc", "d": "e"})
    right = serialize_operation_for_checksum({"d": "e", "a": "bc"})
    assert left == right  # key order independent
    assert serialize_operation_for_checksum({"a": "bc"}) != serialize_operation_for_checksum({"ab": "c"})
    assert args_hash("t", {"x": 1, "y": 2}) == args_hash("t", {"y": 2, "x": 1})
    assert args_hash("t", {"x": 1}) != args_hash("t", {"x": 2})
    items = [ChangeItem(target="a", action="delete")]
    assert compute_checksum("t", "h", items, "s") == compute_checksum("t", "h", items, "s")
    assert compute_checksum("t", "h", items, "s") != compute_checksum("t", "h", items, "other-session")


# ------------------------------------------------------------------ propose / confirm


def test_propose_renders_change_list_and_confirm_is_single_use():
    from distr.core.trust.propose_confirm import ChangeItem, ProposeConfirmError, confirm, propose
    from distr.core.trust.audit import load_mutation_audit
    from distr.core.trust.receipts import load_receipts, verify_receipt_chain

    proposal = propose(
        "email.send",
        {"to": "client@example.com", "subject": "Invoice", "body": "See attached"},
        [ChangeItem(target="email:client@example.com", action="send",
                    detail="subject='Invoice'", after={"to": "client@example.com"})],
        session_id="sess-test",
    )
    assert proposal["checksum"] and proposal["token_id"].startswith("pc-")
    assert "PROPOSED CHANGE: email.send" in proposal["readable"]
    assert "checksum:" in proposal["readable"] and "SEND email:client@example.com" in proposal["readable"]
    assert "expires:" in proposal["readable"]

    args = {"to": "client@example.com", "subject": "Invoice", "body": "See attached"}
    record = confirm(proposal["token_id"], tool="email.send", args=args, session_id="sess-test")
    assert record["tool"] == "email.send" and record["used_at"]

    # replay fails closed
    with pytest.raises(ProposeConfirmError) as excinfo:
        confirm(proposal["token_id"], tool="email.send", args=args, session_id="sess-test")
    assert excinfo.value.code == "replay"

    audit = load_mutation_audit()
    assert any(row["event"] == "proposed" and row["token_id"] == proposal["token_id"] for row in audit)
    assert any(row["event"] == "confirmed" and row["token_id"] == proposal["token_id"] for row in audit)
    assert any(row["event"] == "rejected" and row.get("reason") == "replay" for row in audit)

    # receipts were appended and the chain verifies
    events = [row["event"] for row in load_receipts()]
    assert "mutation_proposed" in events and "mutation_confirmed" in events
    assert verify_receipt_chain()["ok"] is True


def test_fuzz_failures_fail_closed(monkeypatch):
    from distr.core.trust import propose_confirm as pc
    from distr.core.trust.propose_confirm import ChangeItem, ProposeConfirmError, confirm, propose

    args = {"to": "a@b.c", "subject": "Hi", "body": "Body"}
    proposal = propose(
        "email.send", args, [ChangeItem(target="email:a@b.c", action="send", detail="subject='Hi'")],
        session_id="sess-test", ttl_seconds=60,
    )
    token = proposal["token_id"]

    # 1. unknown token
    with pytest.raises(ProposeConfirmError) as exc:
        confirm("pc-does-not-exist", tool="email.send", args=args, session_id="sess-test")
    assert exc.value.code == "invalid_token"

    # 2. argument tampering
    with pytest.raises(ProposeConfirmError) as exc:
        confirm(token, tool="email.send", args={**args, "body": "CHANGED"}, session_id="sess-test")
    assert exc.value.code == "args_mismatch"

    # 3. cross-session reuse
    with pytest.raises(ProposeConfirmError) as exc:
        confirm(token, tool="email.send", args=args, session_id="other-session")
    assert exc.value.code == "session_mismatch"

    # 4. tool mismatch
    with pytest.raises(ProposeConfirmError) as exc:
        confirm(token, tool="board.cancel", args=args, session_id="sess-test")
    assert exc.value.code == "tool_mismatch"

    # 5. expired token
    real_now = pc._now()
    monkeypatch.setattr(pc, "_now", lambda: real_now + timedelta(seconds=120))
    with pytest.raises(ProposeConfirmError) as exc:
        confirm(token, tool="email.send", args=args, session_id="sess-test")
    assert exc.value.code == "expired"
    monkeypatch.setattr(pc, "_now", lambda: real_now)

    # 6. signature tamper in the token store
    state_path = Path(str(pc._state_path()))
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["tokens"][token]["items"][0]["action"] = "archive"
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    with pytest.raises(ProposeConfirmError) as exc:
        confirm(token, tool="email.send", args=args, session_id="sess-test")
    assert exc.value.code == "bad_signature"


# ------------------------------------------------------------------ mutation paths


def test_board_cancel_propose_confirm_and_execute():
    from distr.core.trust.mutations import propose_board_cancel, execute_board_cancel

    proposal = propose_board_cancel(42, reason="Stopped by the user.")
    assert "cancel" in proposal["readable"].lower()
    assert "execution_session:42" in proposal["readable"]
    calls = []
    result = execute_board_cancel(
        proposal["token_id"], session_id_to_cancel=42, reason="Stopped by the user.", executor=lambda sid, **kw: calls.append((sid, kw))
    )
    assert result["executed"] is True
    assert calls == [(42, {"reason": "Stopped by the user."})]

    # wrong session_id in args fails closed (no executor call)
    proposal2 = propose_board_cancel(43, reason="Stop.")
    calls.clear()
    from distr.core.trust.propose_confirm import ProposeConfirmError

    with pytest.raises(ProposeConfirmError):
        execute_board_cancel(proposal2["token_id"], session_id_to_cancel=44, reason="Stop.",
                             executor=lambda *a, **k: calls.append(a))
    assert calls == []


def test_email_send_propose_confirm_and_execute_with_fake_connector():
    from distr.core.trust.mutations import propose_email_send, execute_email_send

    class FakeConnector:
        def __init__(self):
            self.sent = []

        def send_email(self, to, subject, body, body_type, cc, bcc):
            self.sent.append((to, subject, body, cc, bcc))
            return True

    proposal = propose_email_send(to="client@example.com", subject="Invoice", body="Hello client")
    connector = FakeConnector()
    result = execute_email_send(
        proposal["token_id"], to="client@example.com", subject="Invoice", body="Hello client",
        connector=connector,
    )
    assert result["executed"] is True
    assert connector.sent == [("client@example.com", "Invoice", "Hello client", None, None)]

    # second send with a tampered subject is rejected and nothing is sent
    proposal2 = propose_email_send(to="client@example.com", subject="Invoice", body="Hello client")
    from distr.core.trust.propose_confirm import ProposeConfirmError

    with pytest.raises(ProposeConfirmError):
        execute_email_send(proposal2["token_id"], to="client@example.com", subject="Tampered",
                           body="Hello client", connector=connector)
    assert len(connector.sent) == 1


def test_deploy_commit_propose_confirm_and_guard(monkeypatch):
    from distr.core.trust.contract import compile_trust_contract
    from distr.core.trust.deploy import build_deploy_plan
    from distr.core.trust.gate import PolicyDenied, authorize_execution
    from distr.core.trust.mutations import propose_deploy_commit

    monkeypatch.setenv("DECISIONS_PROPOSE_CONFIRM", "enforce")
    contract = compile_trust_contract({
        "id": "wi-deploy", "goal": "Deploy production release", "risk": "high",
        "allowed_write_paths": ["."],
    })
    token = authorize_execution(contract, action="start_turn", mode="enforce")["token"]
    plan = build_deploy_plan(target="prod", command="deploy", rollback_command="rollback",
                             health_check="health")

    def runner(command):
        return 0, f"ok:{command}"

    # no confirmation token under enforce → fail closed before any runner call
    calls = []
    with pytest.raises(PolicyDenied):
        from distr.core.trust.deploy import execute_deploy

        execute_deploy(plan, token=token, approved=True, runner=lambda c: calls.append(c) or (0, "ok"))
    assert calls == []

    # propose → confirm via execute_deploy → executes
    proposal = propose_deploy_commit(plan)
    assert "deploy:prod" in proposal["readable"]
    result = execute_deploy(plan, token=token, approved=True, runner=runner, health_runner=runner,
                            confirmation_token=proposal["token_id"])
    assert result["ok"] is True
    assert result["status"] == "deployed"


def test_legacy_approval_flag_controls_enforcement(monkeypatch):
    from distr.core.trust.gate import PolicyDenied
    from distr.core.trust.mutations import (
        enforce_or_legacy,
        guard_email_send,
        legacy_approval_enabled,
        propose_confirm_enforced,
        propose_email_send,
    )

    monkeypatch.setenv("DECISIONS_PROPOSE_CONFIRM", "enforce")
    assert propose_confirm_enforced() is True
    assert legacy_approval_enabled() is False
    with pytest.raises(PolicyDenied):
        guard_email_send(to="x@y.z", subject="s", body="b")

    # legacy path explicitly re-enabled for one release
    monkeypatch.setenv("DECISIONS_LEGACY_APPROVAL", "1")
    assert legacy_approval_enabled() is True
    assert guard_email_send(to="x@y.z", subject="s", body="b")["mode"] == "legacy_approval"

    # a valid token still works even in legacy mode
    monkeypatch.setenv("DECISIONS_LEGACY_APPROVAL", "0")
    proposal = propose_email_send(to="x@y.z", subject="s", body="b")
    assert enforce_or_legacy(
        "email.send",
        {"to": "x@y.z", "subject": "s", "body": "b", "body_type": "plain", "cc": "", "bcc": ""},
        proposal["token_id"],
    )["mode"] == "token"


# ------------------------------------------------------------------ receipts chain offline


def test_hash_chain_receipts_and_offline_bundle_verification(tmp_path):
    from distr.core.trust.audit import export_audit_bundle, verify_audit_bundle_offline
    from distr.core.trust.receipts import (
        append_receipt,
        ledger_path,
        verify_chain_offline,
        verify_receipt_chain,
    )

    r1 = append_receipt("mutation_proposed", {"tool": "email.send", "checksum": "a" * 64})
    r2 = append_receipt("mutation_confirmed", {"tool": "email.send", "checksum": "a" * 64})
    assert r1 and r2 and r1["prev_hash"] == "0" * 64
    assert r2["prev_hash"] == r1["hash"]
    chain = verify_receipt_chain()
    assert chain["ok"] is True and chain["count"] == 2

    bundle = export_audit_bundle()
    offline = verify_audit_bundle_offline(bundle)
    assert offline["ok"] is True and offline["count"] == 2 and offline["head"] == chain["head"]

    # tampering with an exported receipt fails offline verification
    tampered_bundle = json.loads(json.dumps(bundle))
    tampered_bundle["receipts"][0]["payload"]["tool"] = "board.cancel"
    assert verify_audit_bundle_offline(tampered_bundle)["ok"] is False
    # replaying truncated/edited records directly also fails
    assert verify_chain_offline(tampered_bundle["receipts"])["ok"] is False

    # tampering with the ledger on disk fails chain verification
    lines = ledger_path().read_text(encoding="utf-8").splitlines()
    edited = json.loads(lines[0])
    edited["payload"]["checksum"] = "b" * 64
    lines[0] = json.dumps(edited, sort_keys=True, separators=(",", ":"))
    ledger_path().write_text("\n".join(lines) + "\n", encoding="utf-8")
    from distr.core.trust.receipts import invalidate_receipt_caches

    invalidate_receipt_caches()
    broken = verify_receipt_chain()
    assert broken["ok"] is False
    assert any("content hash does not match" in e for e in broken["errors"])
