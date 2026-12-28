"""Phase 4 acceptance, using real Git, isolated processes, SQLite and Chromium."""
import json
import os
from pathlib import Path
import sys

import pytest

from distr.core.trust.independent import VerificationGate, prepare_verification, replay, read_artifact
from distr.core.workflow.durable_scheduler import DurableScheduler
from distr.core.workflow.relay_engine import (
    AdaptivePolicy, RelayPlan, RelayShard, relay_approval, run_adaptive_relay,
)
from tests.core.test_adaptive_relay import git, LOCAL, route, response, USD


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "evidence"))
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-b", "main")
    (root / "app.py").write_text("VALUE = 1\n")
    git(root, "add", ".")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
        "-c", "core.hooksPath=/dev/null", "commit", "--no-gpg-sign", "-m", "base")
    yield DurableScheduler(root, tmp_path / "queue.db")
    assert git(root, "worktree", "list", "--porcelain").count(b"worktree ") == 1


def case(name, code, expected):
    return dict(assertion=name, version="1", command=[sys.executable, "-B", "-c", code], expected=expected)


def stage(queue, text="VALUE = 2\n", path="app.py", *, extra=(), views=(), fault=None):
    request = "Full contract " + "x" * 500 + " preserve final requirement"
    plan = RelayPlan("41", "9", request, [RelayShard("worker", "builder", "edit", (path,), "logic")],
                     "frozen", ["behaviour", "regression"])
    policy = AdaptivePolicy("account", 20*USD, 3*USD, ("local",), (LOCAL,))
    events = []

    def generate(criteria):
        assert criteria["original_request"] == request
        events.append("locked")
        cases = [case("behaviour", f"from pathlib import Path; print(Path({path!r}).is_file())", "True"),
                 case("regression", "import app; print(app.VALUE > 0)", "True"), *extra]
        if fault:
            cases[0].update(fault)
        return dict(cases=cases, version="v1", views=views, exclusions={"GPU latency": "no GPU calls"})

    policy = prepare_verification(queue, plan, policy, generate)
    queue.enqueue([dict(ticket_id="41", project_id=9, acceptance_checks=plan.acceptance_checks,
                        relay_approval=relay_approval(plan, policy), file_scope=[path], interface_contract="frozen")])
    versions = dict(policy="p1", checks="c1", dependencies="d1")
    gate = VerificationGate(queue, policy, lambda: versions, enabled=True)

    def dispatch(content):
        token = queue.take()

        def build(payload, **options):
            assert events[0] == "locked" and "expected" not in json.dumps(payload)
            return response(options, edits={path: content})

        report = run_adaptive_relay(chat_id=7, scheduler=queue, token=token, plan=plan,
                                    policy=policy, routes=[route(build)])
        assert report["status"] == "staged", report
        return token

    return gate, dispatch(text), versions, dispatch


def review(packet, *, category, view):
    assert packet["request"].endswith("preserve final requirement")
    assert "builder" not in packet and "reasoning" not in packet and packet["evidence"]
    return dict(reviewer="independent-fixture", tree=packet["tree"], status="passed", finding="scope inspected")


def results(report):
    return {c["assertion"]: c["status"] for c in report["evidence"]["checks"]}


def test_control_and_separate_landing(queue):
    gate, token, _, _ = stage(queue)
    gate.enabled = False
    assert gate.verify(token)["state"] == "manual_review"
    gate.enabled = True
    report = gate.verify(token)
    assert report["verified"] and results(report)["GPU latency"] == "not_applicable"
    assert gate.budget.receipt()["reserved_microusd"] == 0
    receipt = report["id"]
    assert gate.handoff(token, receipt)["checks"] == replay(queue.root, report["evidence"])
    with pytest.raises(PermissionError):
        gate.land(token, receipt, authorize=lambda *_: False)
    assert not git(queue.root, "status", "--porcelain")
    assert gate.land(token, receipt, authorize=lambda r, tree: r == receipt and tree == report["evidence"]["candidate"]["tree"])
    assert (queue.root / "app.py").read_text() == "VALUE = 2\n"
    assert queue.status()["41"]["receipt"] == receipt
    assert gate.history("41")[-1]["state"] == "landed"
    with pytest.raises(ValueError):
        gate.land(token, receipt, authorize=lambda *_: True)


@pytest.mark.parametrize("path,source,label,probe,expected", [
    ("permissions.py", "def allowed(role): return True", "deny guest", "import permissions; print(permissions.allowed('guest'))", "False"),
    ("consumer.py", "import app\nresult=app.MISSING", "integration", "import consumer; print(consumer.result)", "1"),
    ("store.py", "def migrate(rows): return []", "retain accounts", "import store; print(len(store.migrate([1,2])))", "2"),
])
def test_seeded_defects(queue, path, source, label, probe, expected):
    gate, token, _, _ = stage(queue, source, path, extra=[case(label, probe, expected)])
    report = gate.verify(token, reviewers={"security": review})
    assert not report["verified"] and results(report)[label] == "failed"
    with pytest.raises(ValueError):
        gate.handoff(token, report["id"])


@pytest.mark.parametrize("fault,status", [
    (dict(command=["/missing-command"]), "unavailable"),
    (dict(command=[sys.executable, "-c", "import time; time.sleep(4)"], timeout=0.05), "unavailable"),
    (dict(command=[sys.executable, "-c", "print('1 skipped')"]), "skipped"),
    (dict(command=[sys.executable, "-c", "pass"]), "unavailable"),
])
def test_absent_evidence(queue, fault, status):
    gate, token, _, _ = stage(queue, fault=fault)
    report = gate.verify(token)
    assert not report["verified"] and results(report)["behaviour"] == status


def test_sensitive_needs_reviewer(queue):
    gate, token, _, _ = stage(queue, path="auth.py")
    missing = gate.verify(token)
    assert not missing["verified"] and results(missing)["security"] == "unavailable"
    assert gate.verify(token, reviewers={"security": review})["verified"]
    assert gate.history("41")[0]["state"] == "superseded"


def test_reverse_cannot_substitute_for_restore(queue):
    gate, token, _, _ = stage(queue, "def restore(rows): return rows[:1]", "migration.py", extra=[
        case("data integrity", "import migration; print(migration.restore([1]))", "[1]"),
        case("data restore", "import migration; print(migration.restore([1,2]))", "[1, 2]")])
    report = gate.verify(token, reviewers={"security": review})
    assert not report["verified"] and results(report)["reverse patch"] == "passed"
    assert results(report)["data restore"] == "failed"
    assert replay(queue.root, json.loads(read_artifact(report["id"])), {"security": review}) == report["evidence"]["checks"]


@pytest.mark.parametrize("change", ["base", "line", "policy", "checks", "dependencies"])
def test_invalidated_at_handoff(queue, change):
    gate, token, versions, _ = stage(queue)
    report = gate.verify(token)
    assert report["verified"]
    if change == "base":
        git(queue.root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
            "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "--no-gpg-sign", "-m", "advance")
    elif change == "line":
        (queue.root / "app.py").write_text("VALUE = 5\n")
    else:
        versions[change] += "changed"
    with pytest.raises(ValueError):
        gate.land(token, report["id"], authorize=lambda *_: True)
    assert gate.history("41")[0]["state"] == "superseded"


def test_reverify_edited_candidate(queue):
    gate, token, _, dispatch = stage(queue)
    first = gate.verify(token)
    queue.pause(fence=True)
    queue.resume()
    second = gate.verify(dispatch("VALUE = 3\n"))
    assert first["verified"] and second["verified"]
    assert first["evidence"]["candidate"]["tree"] != second["evidence"]["candidate"]["tree"]
    old, current = gate.history("41")
    assert old["state"] == "superseded" and old["evidence"] == first["evidence"]
    assert current["state"] == "verified"


@pytest.mark.parametrize("clipped", [False, True])
def test_form_viewports(queue, clipped):
    from playwright.sync_api import sync_playwright

    html = """<!DOCTYPE html><style>
    body {font:16px system-ui; color:#18293f; margin:28px; background:#f2f6fa}
    form {padding:20px; max-width:340px; background:white; border-radius:10px; overflow:hidden}
    input,button {display:block; margin-top:10px; padding:10px; font:inherit; box-sizing:border-box}
    input {width:100%; border:1px solid #789; border-radius:4px}
    button {background:#1542a8; color:white; border:0; border-radius:5px}
    </style><form><label>Email address<input type=email></label><button>Save changes</button></form>"""
    if clipped:
        html += "<style>form{height:48px}</style>"
    views = ["empty 360x260", "empty 800x300"]
    gate, token, _, _ = stage(queue, html, "form.html", views=views, extra=[
        case("journeys", "print('Save changes' in open('form.html').read())", "True"),
        case("accessibility", "print('<label>' in open('form.html').read())", "True")])

    def visual(packet, *, category, view):
        width, height = map(int, view.split()[1].split("x"))
        page = browser.new_page(viewport={"width": width, "height": height})
        try:
            page.set_content((packet["source"] / "form.html").read_text())
            visible = page.evaluate("""() => {
                const box = document.querySelector('form').getBoundingClientRect();
                const button = document.querySelector('button').getBoundingClientRect();
                return button.bottom <= box.bottom && button.right <= box.right && box.right <= innerWidth
            }""")
            return dict(tree=packet["tree"], reviewer="layout-inspector", screenshot=page.screenshot(),
                        finding="Save button visible" if visible else "Save button clipped",
                        status="passed" if visible else "failed")
        finally:
            page.close()

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            report = gate.verify(token, reviewers={"visual": visual})
        finally:
            browser.close()
    assert report["verified"] is not clipped, report
    for view in views:
        assert results(report)["visual: " + view] == ("failed" if clipped else "passed")
    if os.getenv("RELAY_FIXTURE_EVIDENCE"):
        for c in report["evidence"]["checks"]:
            if "screenshot" in c:
                name = ("clipped" if clipped else "control") + c["assertion"].split()[-1] + ".png"
                (Path(os.environ["RELAY_FIXTURE_EVIDENCE"]) / name).write_bytes(read_artifact(c["screenshot"]))


def test_no_receipt_shortcut_or_self_review(queue):
    gate, token, _, _ = stage(queue, path="auth.py")
    assert not queue.accept(token, "invented", changed_paths=["auth.py"])

    def author(packet, **kwargs):
        return {**review(packet, **kwargs), "reviewer": "worker"}

    report = gate.verify(token, reviewers={"security": author})
    assert not report["verified"] and results(report)["security"] == "unavailable"


def test_missing_legacy_suite_and_shadow_probe(queue):
    from distr.core.workflow.adaptive_relay import _checkout
    from distr.core.workflow.swarm_merge import merge_and_verify_worktrees
    from distr.core.trust.shadow_replay import build_shadow_and_rollback_proof

    with _checkout(queue.root, "HEAD") as worker:
        (worker / "app.py").write_text("VALUE = 9\n")
        result = merge_and_verify_worktrees(queue.root, [worker], original_request="update value")
        assert result["status"] == "tests_unavailable" and not result["landed"]
        assert not build_shadow_and_rollback_proof(worker)["ready_to_land"]
    assert not git(queue.root, "status", "--porcelain")


def test_approval_race_and_paused_landing(queue):
    gate, token, _, _ = stage(queue)
    report = gate.verify(token)
    queue.pause()
    with pytest.raises(ValueError, match="paused"):
        gate.land(token, report["id"], authorize=lambda *_: True)
    queue.resume()

    def approve(*args):
        (queue.root / "app.py").write_text("VALUE = 11\n")
        return True

    with pytest.raises(ValueError):
        gate.land(token, report["id"], authorize=approve)
    assert (queue.root / "app.py").read_text() == "VALUE = 11\n"


def test_evidence_loss_invalidates_landing(queue):
    from distr.core.state_store import cas

    gate, token, _, _ = stage(queue)
    report = gate.verify(token)
    cas.blob_path(report["evidence"]["patch"]).unlink()
    with pytest.raises(ValueError, match="missing or corrupt"):
        gate.land(token, report["id"], authorize=lambda *_: True)
    assert gate.history("41")[-1]["state"] == "superseded"
    assert not git(queue.root, "status", "--porcelain")


def test_legacy_patch_check_reports_real_failure(queue, tmp_path):
    from distr.core.work_intake.engine_v2 import enforce_live_qa_gate

    (queue.root / "app.py").write_text("VALUE = 3   \n")
    result = enforce_live_qa_gate(ticket_id=41, project_key="9", project_folder=queue.root,
                                  ticket_text="Update VALUE in app.py",
                                  invariants_db=tmp_path / "inv.db", trust_db=tmp_path / "trust.db")
    assert result["patch_check"]["exit"] != 0 and not result["approved_for_qa"]
