"""Tiered policy engine for tool/tool-action authorization (Trust Kernel v2).

Rules live in TOML files across five priority bands (ported from the Gemini CLI
policy engine model):

    default (1.x) < extension (2.x) < workspace (3.x) < user (4.x) < admin (5.x)

Each rule's effective priority is ``band + priority/1000`` — a higher band beats
any rule in a lower band regardless of its numeric priority. Decisions are
``allow`` | ``ask_user`` | ``deny``; ``ask_user`` is converted to ``deny`` in
non-interactive contexts (no prompt may hang a headless run).

In-process safety checkers (secret_leak, destructive_api, network_egress) are
composed with rule matching: a matching checker escalates the rule decision.

A compiled digest + HMAC signature over the policy files is recorded in the
trust store; if the files drift from that seal the engine fails closed with a
``deny`` (tamper evidence) until the policy is re-sealed.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

DECISIONS = ("allow", "ask_user", "deny")
TIER_BANDS: dict[str, float] = {
    "default": 1.0,
    "extension": 2.0,
    "workspace": 3.0,
    "user": 4.0,
    "admin": 5.0,
}
PROJECT_ROOT = Path(__file__).resolve().parents[3]
POLICY_DIR = PROJECT_ROOT / "policies"


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class PolicyIntegrityError(RuntimeError):
    """Policy files drifted from their sealed digest."""


# ------------------------------------------------------------------ data types


@dataclass(frozen=True)
class Rule:
    name: str
    tool_name: str
    decision: str
    priority: int
    tier: str
    source: str
    modes: tuple[str, ...] = ()
    interactive: bool | None = None
    read_only: bool | None = None
    effective_priority: float = 0.0

    def matches_mode(self, mode: str, interactive: bool) -> bool:
        if self.modes and mode not in self.modes:
            return False
        if self.interactive is not None and bool(self.interactive) != bool(interactive):
            return False
        return True

    def matches_tool(self, tool: str, is_read_only: bool) -> bool:
        if not fnmatch.fnmatch(tool.lower(), self.tool_name.lower()):
            return False
        if self.read_only is not None and self.read_only != is_read_only:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CheckerSpec:
    name: str
    tool_name: str = "*"
    priority: int = 100
    decision: str = "deny"
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PolicyEngine:
    rules: list[Rule] = field(default_factory=list)
    checkers: list[CheckerSpec] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)  # path -> sha256
    tiers_loaded: dict[str, int] = field(default_factory=dict)
    digest: str = ""
    signature: str = ""
    dirs: dict[str, str] = field(default_factory=dict)

    def compiled_canonical(self) -> str:
        return json.dumps(
            {
                "rules": [r.to_dict() for r in self.rules],
                "checkers": [c.to_dict() for c in self.checkers],
                "files": self.files,
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )

    def seal(self) -> dict[str, Any]:
        """Compute and persist the digest + signature in the trust store."""
        from .receipts import signing_key, trust_root

        self.digest = hashlib.sha256(self.compiled_canonical().encode("utf-8")).hexdigest()
        self.signature = hmac.new(signing_key(), self.digest.encode("utf-8"), hashlib.sha256).hexdigest()
        state = {
            "schema": 1,
            "sealed_at": _now_iso(),
            "digest": self.digest,
            "signature": self.signature,
            "files": self.files,
            "tiers_loaded": self.tiers_loaded,
        }
        try:
            from .provenance import record_policy_digest

            record_policy_digest(state)
        except Exception:
            path = integrity_state_path()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            except OSError:
                pass
        return state


def integrity_state_path() -> Path:
    explicit = (os.environ.get("DECISIONS_POLICY_STATE") or "").strip()
    if explicit:
        return Path(explicit)
    try:
        from .receipts import trust_root

        root = trust_root()
    except Exception:
        root = Path(os.path.expanduser("~/.decisions")) / "trust"
    return root / "policy_integrity.json"


def load_integrity_state() -> dict[str, Any] | None:
    path = integrity_state_path()
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def verify_integrity(engine: PolicyEngine) -> dict[str, Any]:
    """Compare the loaded policy with the sealed digest; missing seal is sealed on write."""
    from .receipts import signing_key

    actual = hashlib.sha256(engine.compiled_canonical().encode("utf-8")).hexdigest()
    state = load_integrity_state()
    if state is None:
        return {"ok": True, "sealed": False, "digest": actual, "state": None}
    stored = str(state.get("digest") or "")
    signature = str(state.get("signature") or "")
    expected_sig = hmac.new(signing_key(), stored.encode("utf-8"), hashlib.sha256).hexdigest()
    reasons: list[str] = []
    if not hmac.compare_digest(signature, expected_sig):
        reasons.append("policy seal signature is invalid")
    if stored != actual:
        reasons.append("policy digest differs from the sealed digest (policy files changed without re-seal)")
    return {
        "ok": not reasons,
        "sealed": True,
        "digest": actual,
        "stored_digest": stored,
        "reasons": reasons,
        "state": state,
    }


# ------------------------------------------------------------------ loading


def policy_dirs(workspace_root: str | Path | None = None) -> dict[str, list[Path]]:
    """Resolve policy directories per tier band."""
    dirs: dict[str, list[Path]] = {tier: [] for tier in TIER_BANDS}
    default_dir = (os.environ.get("DECISIONS_POLICY_DIR") or "").strip()
    dirs["default"].append(Path(default_dir) if default_dir else POLICY_DIR)
    plugins_dir = PROJECT_ROOT / "plugins"
    if plugins_dir.is_dir():
        for plugin in sorted(plugins_dir.iterdir()):
            candidate = plugin / "policies"
            if candidate.is_dir():
                dirs["extension"].append(candidate)
    ws = (os.environ.get("DECISIONS_WORKSPACE_POLICY_DIR") or "").strip()
    if ws:
        dirs["workspace"].append(Path(ws))
    else:
        root = Path(workspace_root) if workspace_root else Path(os.environ.get("DECISIONS_PROJECT_DIR") or os.getcwd())
        candidate = root / ".decisions" / "policies"
        if candidate.is_dir():
            dirs["workspace"].append(candidate)
    try:
        from .receipts import trust_root

        user_root = trust_root() / "policies"
    except Exception:
        user_root = Path(os.path.expanduser("~/.decisions/trust/policies"))
    if user_root.is_dir():
        admin = user_root / "admin"
        if admin.is_dir():
            dirs["admin"].append(admin)
        dirs["user"].append(user_root)
    for env_name, tier in (("DECISIONS_EXT_POLICY_DIR", "extension"), ("DECISIONS_USER_POLICY_DIR", "user"),
                           ("DECISIONS_ADMIN_POLICY_DIR", "admin")):
        override = (os.environ.get(env_name) or "").strip()
        if override:
            dirs[tier].append(Path(override))
    return dirs


def _file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_toml(path: Path) -> dict[str, Any]:
    import tomllib

    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - a broken policy file must fail closed
        raise PolicyIntegrityError(f"cannot parse policy {path}: {exc}") from exc


def _validate_decision(value: Any, where: str) -> str:
    decision = str(value or "").strip().lower()
    if decision not in DECISIONS:
        raise PolicyIntegrityError(f"invalid decision {value!r} in {where}")
    return decision


def load_engine(
    *,
    dirs: dict[str, Iterable[str | Path]] | None = None,
    workspace_root: str | Path | None = None,
) -> PolicyEngine:
    tier_dirs = dirs if dirs is not None else policy_dirs(workspace_root)
    engine = PolicyEngine()
    for tier in TIER_BANDS:
        band = TIER_BANDS[tier]
        for raw_dir in tier_dirs.get(tier) or []:
            directory = Path(raw_dir)
            if not directory.is_dir():
                continue
            engine.dirs.setdefault(tier, str(directory))
            for path in sorted(list(directory.glob("*.toml"))):
                data = _parse_toml(path)
                engine.files[str(path)] = _file_sha(path)
                engine.tiers_loaded[tier] = engine.tiers_loaded.get(tier, 0) + 1
                for raw_rule in data.get("rule") or []:
                    if not isinstance(raw_rule, dict):
                        continue
                    priority = int(raw_rule.get("priority") or 0)
                    decision = _validate_decision(raw_rule.get("decision"), str(path))
                    rule = Rule(
                        name=str(raw_rule.get("name") or f"{path.stem}-{priority}"),
                        tool_name=str(raw_rule.get("toolName") or "*"),
                        decision=decision,
                        priority=priority,
                        tier=tier,
                        source=str(path.name),
                        modes=tuple(str(m) for m in (raw_rule.get("modes") or ())),
                        interactive=(bool(raw_rule["interactive"]) if "interactive" in raw_rule else None),
                        read_only=(bool(raw_rule["readOnly"]) if "readOnly" in raw_rule else None),
                        effective_priority=round(band + priority / 1000.0, 4),
                    )
                    engine.rules.append(rule)
                for raw_checker in data.get("safety_checker") or []:
                    if not isinstance(raw_checker, dict):
                        continue
                    engine.checkers.append(
                        CheckerSpec(
                            name=str(raw_checker.get("name") or "").strip(),
                            tool_name=str(raw_checker.get("toolName") or "*"),
                            priority=int(raw_checker.get("priority") or 0),
                            decision=_validate_decision(raw_checker.get("decision") or "deny", str(path)),
                            source=str(path.name),
                        )
                    )
    engine.rules.sort(key=lambda r: (-r.effective_priority, r.name))
    engine.checkers.sort(key=lambda c: (-c.priority, c.name))
    digest = hashlib.sha256(engine.compiled_canonical().encode("utf-8")).hexdigest()
    engine.digest = digest
    return engine


# ------------------------------------------------------------------ safety checkers


_SECRET_PATTERNS = (
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{16,})\b"),
    re.compile(r"\b(AIza[0-9A-Za-z_\-]{20,})\b"),
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,})\b"),
    re.compile(r"\b(AKIA[0-9A-Z]{16})\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)(?:api[_-]?key|secret|password|token)\s*[:=]\s*[\"']?[A-Za-z0-9._\-]{12,}"),
)
_DESTRUCTIVE_PATTERNS = (
    re.compile(r"(?i)\brm\s+-[a-z]*r[a-z]*f[a-z]*\b"),
    re.compile(r"(?i)\brm\s+-[a-z]*f[a-z]*r[a-z]*\b"),
    re.compile(r"(?i)\bmkfs(\.[a-z0-9]+)?\b"),
    re.compile(r"(?i)\bdd\s+if="),
    re.compile(r"(?i)\bdrop\s+(?:table|database|schema)\b"),
    re.compile(r"(?i)\btruncate\s+table\b"),
    re.compile(r"(?i)\bdelete_all\b"),
    re.compile(r"(?i)\bterraform\s+destroy\b"),
    re.compile(r"(?i)\bkubectl\s+delete\s+(?:namespace|deployment|pvc)\b"),
    re.compile(r"(?i)\bkill\s+-9\b"),
    re.compile(r"(?i)\bshutdown\b"),
)
_DESTRUCTIVE_TOOLS = {"deploy.destroy", "db.drop", "files.delete_all", "board.delete_all", "system.shutdown"}
_URL_RE = re.compile(r"https?://([^\s\"'<>/]+)", re.I)
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]", "host.docker.internal"}


def _flatten_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str, sort_keys=True)
    except Exception:
        return str(value)


def _checker_secret_leak(ctx: dict[str, Any]) -> str | None:
    text = _flatten_text(ctx.get("args"))
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            return f"secret-like value in arguments ({pattern.pattern[:24]}...)"
    return None


def _checker_destructive_api(ctx: dict[str, Any]) -> str | None:
    tool = str(ctx.get("tool") or "").lower()
    if tool in _DESTRUCTIVE_TOOLS:
        return f"destructive tool {tool}"
    text = _flatten_text(ctx.get("args"))
    for pattern in _DESTRUCTIVE_PATTERNS:
        if pattern.search(text):
            return f"destructive operation pattern ({pattern.pattern[:28]}...)"
    return None


def _checker_network_egress(ctx: dict[str, Any]) -> str | None:
    allow = {
        host.strip().lower()
        for host in (os.environ.get("DECISIONS_EGRESS_ALLOWLIST") or "").split(",")
        if host.strip()
    } | _LOCAL_HOSTS
    text = _flatten_text(ctx.get("args"))
    hosts: list[str] = []
    for match in _URL_RE.finditer(text):
        host = match.group(1).split("@")[-1].split(":")[0].lower()
        if host:
            hosts.append(host)
    explicit_host = ctx.get("args", {}).get("host") if isinstance(ctx.get("args"), dict) else None
    if explicit_host:
        hosts.append(str(explicit_host).split(":")[0].lower())
    blocked = sorted({h for h in hosts if h not in allow})
    if blocked:
        return f"network egress to non-allowlisted host(s): {', '.join(blocked[:3])}"
    return None


CHECKERS: dict[str, Callable[[dict[str, Any]], str | None]] = {
    "secret_leak": _checker_secret_leak,
    "destructive_api": _checker_destructive_api,
    "network_egress": _checker_network_egress,
}


# ------------------------------------------------------------------ evaluation


def tool_read_only_map() -> dict[str, bool]:
    """Read-only flags from the MCP tool registry (mutating = False)."""
    out: dict[str, bool] = {}
    try:
        from distr.core.mcp_server.registry import load_registry

        reg = load_registry()
        for spec in reg.tools.values():
            out[spec.name] = bool(spec.readOnly)
    except Exception:
        pass
    try:
        from distr.core.trust.deploy import build_deploy_plan  # noqa: F401  (import check only)
    except Exception:
        pass
    out.setdefault("invoke_agent", True)
    for name in ("board.cancel", "deploy.commit", "email.send", "shell.exec", "files.delete"):
        out.setdefault(name, False)
    return out


def current_mode(explicit: str | None = None) -> str:
    mode = str(explicit if explicit is not None else (os.environ.get("DECISIONS_POLICY_MODE") or "default")).strip().lower()
    return mode or "default"


def current_interactive(explicit: bool | None = None, mode: str | None = None) -> bool:
    if explicit is not None:
        return bool(explicit)
    if (mode or current_mode()) == "non-interactive":
        return False
    raw = (os.environ.get("DECISIONS_NON_INTERACTIVE") or "").strip().lower()
    return raw not in {"1", "true", "yes", "on"}


def _default_meta(tool: str, tool_meta: dict[str, bool] | None) -> bool:
    meta = tool_meta if tool_meta is not None else tool_read_only_map()
    return bool(meta.get(tool, False))


def evaluate(
    engine: PolicyEngine,
    tool: str,
    args: dict[str, Any] | None = None,
    *,
    mode: str | None = None,
    interactive: bool | None = None,
    tool_meta: dict[str, bool] | None = None,
    skip_integrity: bool = False,
) -> dict[str, Any]:
    """Evaluate one tool call against the tiered policy and safety checkers."""
    resolved_mode = current_mode(mode)
    resolved_interactive = current_interactive(interactive, resolved_mode)
    resolved_tool = str(tool or "").strip()
    call_args = args if isinstance(args, dict) else {}

    base = {
        "tool": resolved_tool,
        "mode": resolved_mode,
        "interactive": resolved_interactive,
        "policy_digest": engine.digest,
    }

    if not skip_integrity:
        integrity = verify_integrity(engine)
        if not integrity.get("ok"):
            return {
                **base,
                "decision": "deny",
                "allowed": False,
                "reasons": list(integrity.get("reasons") or ["policy integrity check failed"]),
                "matched_rule": None,
                "tier": None,
                "effective_priority": 0.0,
                "checker_hits": [],
                "integrity_ok": False,
            }

    is_read_only = _default_meta(resolved_tool, tool_meta)
    matched: Rule | None = None
    for rule in engine.rules:
        if rule.matches_mode(resolved_mode, resolved_interactive) and rule.matches_tool(resolved_tool, is_read_only):
            matched = rule
            break

    decision = matched.decision if matched is not None else "deny"
    reasons: list[str] = []
    if matched is None:
        reasons.append("no policy rule matched this tool/mode; default deny")
    else:
        reasons.append(f"rule {matched.name!r} ({matched.tier}, priority {matched.priority}) -> {decision}")

    # Safety checkers escalate after rule evaluation.
    checker_hits: list[dict[str, Any]] = []
    checker_ctx = {"tool": resolved_tool, "args": call_args, "mode": resolved_mode, "read_only": is_read_only}
    for spec in engine.checkers:
        if not fnmatch.fnmatch(resolved_tool.lower(), spec.tool_name.lower()):
            continue
        fn = CHECKERS.get(spec.name)
        if fn is None:
            continue
        hit = fn(checker_ctx)
        if hit:
            checker_hits.append({"name": spec.name, "detail": hit, "priority": spec.priority,
                                 "decision": spec.decision})
    for hit in checker_hits:
        reasons.append(f"safety checker {hit['name']}: {hit['detail']}")
        if hit["decision"] == "deny":
            decision = "deny"
        elif hit["decision"] == "ask_user" and decision == "allow":
            decision = "ask_user"

    if decision == "ask_user" and not resolved_interactive:
        decision = "deny"
        reasons.append("ask_user is forbidden in non-interactive mode; failing closed")

    return {
        **base,
        "decision": decision,
        "allowed": decision == "allow",
        "reasons": reasons,
        "matched_rule": matched.to_dict() if matched else None,
        "tier": matched.tier if matched else None,
        "effective_priority": matched.effective_priority if matched else 0.0,
        "checker_hits": checker_hits,
        "integrity_ok": True,
    }


def authorize_tool_action(
    tool: str,
    args: dict[str, Any] | None = None,
    *,
    mode: str | None = None,
    interactive: bool | None = None,
    tool_meta: dict[str, bool] | None = None,
    engine: PolicyEngine | None = None,
) -> dict[str, Any]:
    """Entry point used by the gate: load engine, evaluate, record telemetry."""
    eng = engine if engine is not None else load_engine()
    result = evaluate(eng, tool, args, mode=mode, interactive=interactive, tool_meta=tool_meta)
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "policy_evaluated",
            tool=tool,
            mode=result["mode"],
            decision=result["decision"],
            interactive=bool(result["interactive"]),
            matched_rule=(result.get("matched_rule") or {}).get("name"),
            tier=result.get("tier"),
            checker_hits=[h["name"] for h in result.get("checker_hits") or []],
        )
    except Exception:
        pass
    return result


def require_tool_action(
    tool: str,
    args: dict[str, Any] | None = None,
    *,
    mode: str | None = None,
    interactive: bool | None = None,
    tool_meta: dict[str, bool] | None = None,
    engine: PolicyEngine | None = None,
) -> dict[str, Any]:
    """Authorize or raise ``PolicyDenied`` (allow / deny / ask_user-not-allowed)."""
    from .gate import PolicyDenied

    result = authorize_tool_action(tool, args, mode=mode, interactive=interactive,
                                  tool_meta=tool_meta, engine=engine)
    if result["decision"] == "allow":
        return result
    raise PolicyDenied(tool, result["reasons"], decision={
        "action": "deny" if result["decision"] == "deny" else "require_approval",
        "allowed": False,
        "reasons": result["reasons"],
        "checker_hits": result.get("checker_hits") or [],
    }, entry_point="policy_engine", contract_id=str(result.get("policy_digest") or ""))


# ------------------------------------------------------------------ CLI


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(prog="decisions policy", description="DecisionsAI tiered tool policy")
    sub = parser.add_subparsers(dest="command", required=True)
    p_check = sub.add_parser("check", help="Evaluate one tool call against the policy")
    p_check.add_argument("--tool", required=True)
    p_check.add_argument("--args", default="{}")
    p_check.add_argument("--mode", default="default")
    p_check.add_argument("--non-interactive", dest="non_interactive", action="store_true")
    p_check.add_argument("--json", dest="as_json", action="store_true")
    sub.add_parser("seal", help="Write the policy digest + signature")
    sub.add_parser("verify", help="Verify the policy seal")
    p_show = sub.add_parser("show", help="Show loaded rules and checkers")
    p_show.add_argument("--json", dest="as_json", action="store_true")
    args = parser.parse_args(argv)

    engine = load_engine()
    if args.command == "seal":
        state = engine.seal()
        print(f"sealed policy digest={state['digest'][:16]} files={len(state['files'])}")
        return 0
    if args.command == "verify":
        state = verify_integrity(engine)
        print(json.dumps(state, indent=2, default=str))
        return 0 if state.get("ok") else 1
    if args.command == "check":
        call_args = json.loads(args.args or "{}")
        result = evaluate(engine, args.tool, call_args, mode=args.mode,
                          interactive=(not args.non_interactive))
        if args.as_json:
            print(json.dumps(result, indent=2, default=str))
        else:
            print(f"{result['tool']} [{result['mode']}]: {result['decision']}")
            for reason in result["reasons"]:
                print(f"  - {reason}")
        return 0 if result["decision"] == "allow" else 1
    if args.command == "show":
        if args.as_json:
            print(json.dumps({"rules": [r.to_dict() for r in engine.rules],
                              "checkers": [c.to_dict() for c in engine.checkers],
                              "digest": engine.digest}, indent=2, default=str))
        else:
            print(f"rules: {len(engine.rules)} checkers: {len(engine.checkers)}")
            for r in engine.rules:
                print(f"  {r.effective_priority:5.2f} {r.tier:10s} {r.name:38s} {r.tool_name:18s} -> {r.decision}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
