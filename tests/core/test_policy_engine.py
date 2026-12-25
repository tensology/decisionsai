"""Phase 3 Trust Kernel v2 — tiered TOML policy engine tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TIERS = ("default", "extension", "workspace", "user", "admin")


def _toml_rule(
    name: str,
    decision: str,
    priority: int,
    *,
    tool: str = "*",
    modes: list[str] | None = None,
    interactive: bool | None = None,
    read_only: bool | None = None,
) -> str:
    lines = [
        "[[rule]]",
        f'name = "{name}"',
        f'toolName = "{tool}"',
        f'decision = "{decision}"',
        f"priority = {priority}",
    ]
    if modes:
        lines.append("modes = [" + ", ".join(f'"{m}"' for m in modes) + "]")
    if interactive is not None:
        lines.append(f"interactive = {'true' if interactive else 'false'}")
    if read_only is not None:
        lines.append(f"readOnly = {'true' if read_only else 'false'}")
    return "\n".join(lines) + "\n"


def _policy_dir(tmp_path: Path, name: str, *contents: str) -> Path:
    directory = tmp_path / name
    directory.mkdir(parents=True, exist_ok=True)
    for index, content in enumerate(contents):
        (directory / f"{name}-{index}.toml").write_text(content, encoding="utf-8")
    return directory


def _engine(tmp_path, monkeypatch, tier_dirs: dict[str, list[Path]]):
    from distr.core.trust.policy_engine import load_engine

    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "no-state.json"))
    return load_engine(dirs=tier_dirs)


def _eval(engine, tool="sample.tool", args=None, *, mode="default", interactive=True,
          meta=None):
    from distr.core.trust.policy_engine import evaluate

    return evaluate(engine, tool, args or {}, mode=mode, interactive=interactive,
                    tool_meta=meta if meta is not None else {tool: True})


# ------------------------------------------------------------------ precedence matrix


@pytest.mark.parametrize(
    "lower,higher",
    [
        ("default", "extension"),
        ("extension", "workspace"),
        ("workspace", "user"),
        ("user", "admin"),
    ],
)
@pytest.mark.parametrize("higher_decision,expected", [("allow", "allow"), ("deny", "deny")])
def test_higher_tier_band_beats_lower_band_regardless_of_numeric_priority(
    tmp_path, monkeypatch, lower, higher, higher_decision, expected
):
    """A high-priority rule in a lower band must never beat a low-priority rule in a higher band."""
    dirs = {tier: [] for tier in TIERS}
    low_decision = "deny" if higher_decision == "allow" else "allow"
    dirs[lower].append(_policy_dir(tmp_path, f"{lower}-low", _toml_rule("low-band", low_decision, 900)))
    dirs[higher].append(_policy_dir(tmp_path, f"{higher}-high", _toml_rule("high-band", higher_decision, 10)))
    engine = _engine(tmp_path, monkeypatch, dirs)
    result = _eval(engine)
    assert result["decision"] == expected
    assert result["tier"] == higher
    assert result["matched_rule"]["name"] == "high-band"


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize(
    "deny_priority,allow_priority,expected,expected_name",
    [(900, 5, "deny", "deny-rule"), (5, 900, "allow", "allow-rule")],
)
def test_within_band_higher_priority_wins(tmp_path, monkeypatch, tier, deny_priority, allow_priority,
                                           expected, expected_name):
    dirs = {t: [] for t in TIERS}
    directory = tmp_path / f"{tier}-win"
    directory.mkdir(parents=True)
    (directory / "deny.toml").write_text(_toml_rule("deny-rule", "deny", deny_priority), encoding="utf-8")
    (directory / "allow.toml").write_text(_toml_rule("allow-rule", "allow", allow_priority), encoding="utf-8")
    dirs[tier].append(directory)
    engine = _engine(tmp_path, monkeypatch, dirs)
    result = _eval(engine)
    assert result["decision"] == expected
    assert result["tier"] == tier
    assert result["matched_rule"]["name"] == expected_name


def test_mode_filtering_skips_rules_outside_their_modes(tmp_path, monkeypatch):
    dirs = {t: [] for t in TIERS}
    directory = tmp_path / "default-policies"
    directory.mkdir()
    (directory / "rules.toml").write_text(
        _toml_rule("plan-only-deny", "deny", 900, modes=["plan"])
        + "\n"
        + _toml_rule("default-allow", "allow", 10, modes=["default"]),
        encoding="utf-8",
    )
    dirs["default"].append(directory)
    engine = _engine(tmp_path, monkeypatch, dirs)
    assert _eval(engine, mode="default")["decision"] == "allow"
    assert _eval(engine, mode="default")["matched_rule"]["name"] == "default-allow"
    in_plan = _eval(engine, mode="plan")
    assert in_plan["decision"] == "deny"
    assert in_plan["matched_rule"]["name"] == "plan-only-deny"


def test_interactive_filtering(tmp_path, monkeypatch):
    dirs = {t: [] for t in TIERS}
    directory = tmp_path / "default-policies"
    directory.mkdir()
    (directory / "rules.toml").write_text(
        _toml_rule("non-interactive-deny", "deny", 900, interactive=False)
        + _toml_rule("always-allow", "allow", 10),
        encoding="utf-8",
    )
    dirs["default"].append(directory)
    engine = _engine(tmp_path, monkeypatch, dirs)
    interactive_result = _eval(engine, interactive=True)
    assert interactive_result["decision"] == "allow"
    assert interactive_result["matched_rule"]["name"] == "always-allow"
    non_interactive = _eval(engine, interactive=False)
    assert non_interactive["decision"] == "deny"
    assert non_interactive["matched_rule"]["name"] == "non-interactive-deny"


def test_read_only_filtering(tmp_path, monkeypatch):
    dirs = {t: [] for t in TIERS}
    directory = tmp_path / "default-policies"
    directory.mkdir()
    (directory / "rules.toml").write_text(
        _toml_rule("ro-boost", "deny", 900, read_only=True)
        + _toml_rule("base", "allow", 10),
        encoding="utf-8",
    )
    dirs["default"].append(directory)
    engine = _engine(tmp_path, monkeypatch, dirs)
    read_tool = _eval(engine, tool="a", meta={"a": True})
    assert read_tool["decision"] == "deny" and read_tool["matched_rule"]["name"] == "ro-boost"
    write_tool = _eval(engine, tool="b", meta={"b": False})
    assert write_tool["decision"] == "allow" and write_tool["matched_rule"]["name"] == "base"


def test_no_matching_rule_is_default_deny(tmp_path, monkeypatch):
    dirs = {t: [] for t in TIERS}
    directory = tmp_path / "default-policies"
    directory.mkdir()
    (directory / "rules.toml").write_text(
        _toml_rule("only-email", "allow", 100, tool="email.send"), encoding="utf-8"
    )
    dirs["default"].append(directory)
    engine = _engine(tmp_path, monkeypatch, dirs)
    result = _eval(engine, tool="shell.exec", meta={"shell.exec": False})
    assert result["decision"] == "deny"
    assert any("no policy rule matched" in reason for reason in result["reasons"])


def test_ask_user_is_converted_to_deny_when_non_interactive(tmp_path, monkeypatch):
    dirs = {t: [] for t in TIERS}
    directory = tmp_path / "default-policies"
    directory.mkdir()
    (directory / "rules.toml").write_text(
        _toml_rule("mutations-ask", "ask_user", 100, read_only=False), encoding="utf-8"
    )
    dirs["default"].append(directory)
    engine = _engine(tmp_path, monkeypatch, dirs)
    interactive = _eval(engine, tool="email.send", interactive=True, meta={"email.send": False})
    assert interactive["decision"] == "ask_user" and interactive["allowed"] is False
    non_interactive = _eval(engine, tool="email.send", interactive=False, meta={"email.send": False})
    assert non_interactive["decision"] == "deny"
    assert any("ask_user is forbidden in non-interactive mode" in r for r in non_interactive["reasons"])


# ------------------------------------------------------------------ built-in policies


def test_builtin_policies_cover_modes_and_non_interactive_never_hangs(monkeypatch):
    from distr.core.trust.policy_engine import load_engine, evaluate, require_tool_action
    from distr.core.trust.gate import PolicyDenied

    monkeypatch.setenv("DECISIONS_POLICY_STATE", "/tmp/decisions-no-policy-state.json")
    engine = load_engine()
    assert engine.digest and engine.rules and engine.checkers

    # read-only mode: declared read-only tool allowed, mutating tool denied
    meta = {"decisions_route_skills": True, "shell.exec": False, "ask_user": True}
    ro_read = evaluate(engine, "decisions_route_skills", {}, mode="read-only", interactive=True, tool_meta=meta)
    assert ro_read["decision"] == "allow"
    ro_write = evaluate(engine, "shell.exec", {}, mode="read-only", interactive=True, tool_meta=meta)
    assert ro_write["decision"] == "deny"

    # plan mode: mutation asks, non-interactive fails closed without waiting
    plan_write = evaluate(engine, "shell.exec", {}, mode="plan", interactive=True, tool_meta=meta)
    assert plan_write["decision"] == "ask_user"
    plan_ni = evaluate(engine, "shell.exec", {}, mode="non-interactive", interactive=False, tool_meta=meta)
    assert plan_ni["decision"] == "deny"

    # non-interactive: read-only allowed, mutation denied, ask_user tool denied
    ni_read = evaluate(engine, "decisions_route_skills", {}, mode="non-interactive", interactive=False, tool_meta=meta)
    assert ni_read["decision"] == "allow"
    ni_ask = evaluate(engine, "ask_user", {}, mode="non-interactive", interactive=False, tool_meta=meta)
    assert ni_ask["decision"] == "deny"

    with pytest.raises(PolicyDenied):
        require_tool_action("shell.exec", {}, mode="non-interactive", interactive=False, tool_meta=meta, engine=engine)


# ------------------------------------------------------------------ safety checkers


def test_checker_secret_leak_denies(monkeypatch):
    from distr.core.trust.policy_engine import load_engine, evaluate

    monkeypatch.setenv("DECISIONS_POLICY_STATE", "/tmp/decisions-no-policy-state.json")
    engine = load_engine()
    meta = {"email.send": False}
    clean = evaluate(engine, "email.send", {"to": "a@b.c", "body": "hello"}, mode="write",
                     interactive=True, tool_meta=meta)
    assert clean["decision"] == "ask_user"
    leaky = evaluate(engine, "email.send", {"to": "a@b.c", "body": "key sk-abcdefghijklmnopqrstuvwxyz"},
                     mode="write", interactive=True, tool_meta=meta)
    assert leaky["decision"] == "deny"
    assert any(h["name"] == "secret_leak" for h in leaky["checker_hits"])


def test_checker_destructive_api_denies(monkeypatch):
    from distr.core.trust.policy_engine import load_engine, evaluate

    monkeypatch.setenv("DECISIONS_POLICY_STATE", "/tmp/decisions-no-policy-state.json")
    engine = load_engine()
    meta = {"shell.exec": False}
    result = evaluate(engine, "shell.exec", {"command": "rm -rf /var/data"}, mode="yolo",
                      interactive=True, tool_meta=meta)
    assert result["decision"] == "deny"
    assert any(h["name"] == "destructive_api" for h in result["checker_hits"])
    safe = evaluate(engine, "shell.exec", {"command": "pytest -q"}, mode="yolo",
                    interactive=True, tool_meta=meta)
    assert safe["decision"] == "allow"


def test_checker_network_egress_escalates_and_respects_allowlist(monkeypatch):
    from distr.core.trust.policy_engine import load_engine, evaluate

    monkeypatch.setenv("DECISIONS_POLICY_STATE", "/tmp/decisions-no-policy-state.json")
    monkeypatch.delenv("DECISIONS_EGRESS_ALLOWLIST", raising=False)
    engine = load_engine()
    meta = {"web.fetch": True}
    external = evaluate(engine, "web.fetch", {"url": "https://evil.example.com/x"}, mode="default",
                        interactive=True, tool_meta=meta)
    assert external["decision"] == "ask_user"
    assert any(h["name"] == "network_egress" for h in external["checker_hits"])
    non_interactive = evaluate(engine, "web.fetch", {"url": "https://evil.example.com/x"}, mode="default",
                               interactive=False, tool_meta=meta)
    assert non_interactive["decision"] == "deny"
    local = evaluate(engine, "web.fetch", {"url": "http://127.0.0.1:8765/api"}, mode="default",
                     interactive=True, tool_meta=meta)
    assert local["decision"] == "allow"
    monkeypatch.setenv("DECISIONS_EGRESS_ALLOWLIST", "evil.example.com")
    allowlisted = evaluate(engine, "web.fetch", {"url": "https://evil.example.com/x"}, mode="default",
                           interactive=True, tool_meta=meta)
    assert allowlisted["decision"] == "allow"


# ------------------------------------------------------------------ integrity / tamper


def test_policy_seal_detects_tampering(tmp_path, monkeypatch):
    from distr.core.trust.policy_engine import load_engine, evaluate, policy_dirs

    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "trust" / "policy_integrity.json"))
    monkeypatch.setenv("DECISIONS_POLICY_DIR", str(tmp_path / "policies"))
    monkeypatch.setenv("DECISIONS_WORKSPACE_POLICY_DIR", str(tmp_path / "ws-policies"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    directory = _policy_dir(tmp_path, "policies", _toml_rule("base-allow", "allow", 10))
    engine = load_engine(dirs={"default": [directory]})
    engine.seal()
    ok = evaluate(engine, "anything", {}, mode="default", interactive=True,
                  tool_meta={"anything": True})
    assert ok["decision"] == "allow"
    assert ok["integrity_ok"] is True

    # tamper with the sealed policy file
    (directory / "policies-0.toml").write_text(_toml_rule("base-allow", "allow", 10) +
                                               _toml_rule("sneaky", "allow", 900), encoding="utf-8")
    tampered = load_engine(dirs={"default": [directory]})
    result = evaluate(tampered, "anything", {}, mode="default", interactive=True,
                      tool_meta={"anything": True})
    assert result["decision"] == "deny"
    assert result["integrity_ok"] is False
    assert any("sealed digest" in r or "integrity" in r for r in result["reasons"])


def test_invalid_policy_file_fails_closed(tmp_path, monkeypatch):
    from distr.core.trust.policy_engine import PolicyIntegrityError, load_engine

    directory = tmp_path / "broken"
    directory.mkdir()
    (directory / "bad.toml").write_text("[[rule\nname = 'oops'", encoding="utf-8")
    with pytest.raises(PolicyIntegrityError):
        load_engine(dirs={"default": [directory]})
