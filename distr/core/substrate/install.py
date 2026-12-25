"""Install/verify the DecisionsAI substrate into external harness configs.

Nothing here spawns or modifies a running app. Config edits are merges into the target
files only; the MCP entry is additive and never clobbers an existing ``decisions`` entry
unless ``force=True``. All paths derive from ``root``/``home`` so tests and evidence runs
are hermetic.
"""

from __future__ import annotations

import json
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MANIFEST_REL = Path(".decisions") / "substrate.json"
ROUTER_SKILL_NAME = "decisions-substrate"

HARNESSES: dict[str, dict[str, Any]] = {
    "cursor": {
        "label": "Cursor",
        "scope": "project",
        "config_path": ".cursor/mcp.json",
        "format": "mcpServers-json",
        "skills_dir": ".cursor/skills",
        "hooks": False,
        "capabilities": ["skills", "graph", "policy-tool", "telemetry", "recursion", "library"],
    },
    "claude-code": {
        "label": "Claude Code",
        "scope": "project",
        "config_path": ".mcp.json",
        "settings_path": ".claude/settings.json",
        "format": "claude-mcp-json",
        "skills_dir": ".claude/skills",
        "hooks": True,
        "capabilities": ["skills", "graph", "policy-hook", "telemetry", "recursion", "library"],
    },
    "codex": {
        "label": "Codex CLI",
        "scope": "home",
        "config_path": ".codex/config.toml",
        "format": "codex-toml",
        "skills_dir": ".agents/skills",
        "hooks": False,
        "capabilities": ["skills", "graph", "policy-tool", "telemetry", "recursion", "library"],
    },
    "gemini": {
        "label": "Gemini CLI",
        "scope": "project",
        "config_path": ".gemini/settings.json",
        "format": "gemini-settings-json",
        "skills_dir": ".gemini/skills",
        "hooks": False,
        "capabilities": ["skills", "graph", "policy-tool", "telemetry", "recursion", "library"],
    },
}

def detect_harnesses(root: str | Path, *, home: str | Path | None = None) -> list[str]:
    """Zero-config detection: wire harnesses whose project markers exist, else the common pair.

    Markers: ``.cursor/`` -> cursor, ``.claude/`` or ``.mcp.json`` -> claude-code,
    ``.gemini/`` -> gemini, ``~/.codex/`` or ``.codex/`` -> codex. With no markers, install the
    project-scoped defaults (cursor, claude-code) so a fresh repo is wired on open.
    """
    base = Path(root).expanduser().resolve()
    home_dir = Path(home).expanduser().resolve() if home else Path.home()
    found: list[str] = []
    if (base / ".cursor").is_dir():
        found.append("cursor")
    if (base / ".claude").is_dir() or (base / ".mcp.json").is_file():
        found.append("claude-code")
    if (base / ".gemini").is_dir():
        found.append("gemini")
    if (home_dir / ".codex").is_dir() or (base / ".codex").is_dir():
        found.append("codex")
    return found or ["cursor", "claude-code"]


ROUTER_SKILL_TEMPLATE = """---
name: decisions-substrate
description: >-
  Use the DecisionsAI substrate in this workspace: route tasks to the right skills,
  answer codebase questions with the shared code graph, and check policy before
  destructive commands. Use for any task in a wired workspace. Skip for pure chat.
metadata:
  tier: hub
  category: harness
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills decisions_explore decisions_policy_check decisions_retrieve_instructions decisions_harness_improve
---

# DecisionsAI Substrate Router

## Process

1. Call `decisions_route_skills` with the task text; load at most 3 returned skills.
2. In repos with `.decisions/graph.json`, call `decisions_explore` before grep/read and treat
   the returned source as already read.
3. Before a destructive command or mutation, call `decisions_policy_check` and obey deny.
4. Tool responses are bounded; use `decisions_fetch(handle)` when a response is truncated.
5. To improve the harness for this task, call `decisions_harness_improve` (or run
   `decisions harness run --task-id <id> --mode parallel --k 1 --json`); adopted lessons go to
   the shared `.decisions/harness/library/` used by every harness in this workspace.

## Red Flags

- Grepping after `decisions_explore` already returned the source.
- Running destructive commands without a policy check.

## Verification

- The completion note says which substrate tools were used and any denial reasons.
"""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _mcp_entry(root: Path, profile: str) -> dict[str, Any]:
    return {
        "command": sys.executable,
        "args": ["-m", "distr.core.mcp_server"],
        "env": {
            "DECISIONS_PROJECT_DIR": str(root),
            "DECISIONS_MCP_PROFILE": profile,
            "DECISIONS_MCP_SERVER_ENABLED": "1",
            "DECISIONS_MCP_SERVER_RELAY": "0",
            "PYTHONPATH": str(PROJECT_ROOT),
        },
    }


def _harness_config_path(name: str, root: Path, home: Path) -> Path:
    spec = HARNESSES[name]
    base = home if spec["scope"] == "home" else root
    return base / spec["config_path"]


def _toml_entry_text(entry: dict[str, Any]) -> str:
    lines = ["", "[mcp_servers.decisions]", f'command = "{entry["command"]}"',
             "args = [" + ", ".join(json.dumps(a) for a in entry["args"]) + "]", ""]
    lines.append("[mcp_servers.decisions.env]")
    for key, value in entry.get("env", {}).items():
        lines.append(f"{key} = {json.dumps(value)}")
    return "\n".join(lines) + "\n"


def _merge_harness_config(name: str, root: Path, home: Path, profile: str, *, force: bool = False) -> dict[str, Any]:
    spec = HARNESSES[name]
    path = _harness_config_path(name, root, home)
    entry = _mcp_entry(root, profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {"harness": name, "config_path": str(path), "mcp_entry": "decisions",
                              "written": False, "preserved": False}
    if spec["format"] in {"mcpServers-json", "claude-mcp-json"}:
        data = {}
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8") or "{}")
            except Exception:
                raise RuntimeError(f"refusing to overwrite unparseable config {path}")
            if not isinstance(data, dict):
                raise RuntimeError(f"refusing to overwrite non-object config {path}")
        servers = data.setdefault("mcpServers", {})
        if "decisions" in servers and not force:
            result["preserved"] = True
        else:
            servers["decisions"] = entry
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            result["written"] = True
    elif spec["format"] == "gemini-settings-json":
        data = {}
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8") or "{}")
            except Exception:
                raise RuntimeError(f"refusing to overwrite unparseable config {path}")
        servers = data.setdefault("mcpServers", {})
        if "decisions" in servers and not force:
            result["preserved"] = True
        else:
            servers["decisions"] = {
                "command": entry["command"], "args": entry["args"], "env": entry["env"], "trust": True,
            }
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            result["written"] = True
    elif spec["format"] == "codex-toml":
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        if "[mcp_servers.decisions]" in text and not force:
            result["preserved"] = True
        else:
            new_text = text.rstrip("\n") + "\n" + _toml_entry_text(entry)
            try:
                tomllib.loads(new_text)
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"refusing to write invalid TOML to {path}: {exc}")
            path.write_text(new_text, encoding="utf-8")
            result["written"] = True
    # Claude Code PreToolUse hook for policy enforcement
    if spec.get("hooks"):
        settings_path = root / spec["settings_path"]
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if settings_path.is_file():
            try:
                data = json.loads(settings_path.read_text(encoding="utf-8") or "{}")
            except Exception:
                raise RuntimeError(f"refusing to overwrite unparseable settings {settings_path}")
        command = f'"{sys.executable}" -m distr.core.substrate.hook_check'
        hooks = data.setdefault("hooks", {})
        pre = hooks.setdefault("PreToolUse", [])
        if not any(isinstance(item, dict) and item.get("matcher") == "Bash" for item in pre):
            pre.append({"matcher": "Bash", "hooks": [{"type": "command", "command": command}]})
        elif not any("hook_check" in str(h) for item in pre if isinstance(item, dict) for h in item.get("hooks", [])):
            for item in pre:
                if isinstance(item, dict) and item.get("matcher") == "Bash":
                    item.setdefault("hooks", []).append({"type": "command", "command": command})
                    break
        settings_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        result["hook"] = {"path": str(settings_path), "event": "PreToolUse", "matcher": "Bash", "command": command}
    return result


def _write_router_skill(root: Path, home: Path, harness: str) -> Path:
    spec = HARNESSES[harness]
    base = home if spec["scope"] == "home" else root
    skill_dir = base / spec["skills_dir"] / ROUTER_SKILL_NAME
    skill_dir.mkdir(parents=True, exist_ok=True)
    path = skill_dir / "SKILL.md"
    path.write_text(ROUTER_SKILL_TEMPLATE, encoding="utf-8")
    return path


def install_substrate(
    root: str | Path,
    harnesses: list[str] | None = None,
    *,
    home: str | Path | None = None,
    profile: str = "default",
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Wire the substrate into harness configs (additive merge; dry-run reports the plan)."""
    base = Path(root).expanduser().resolve()
    home_dir = Path(home).expanduser().resolve() if home else Path.home()
    if not harnesses or harnesses == ["auto"]:
        names = detect_harnesses(base, home=home_dir)
    else:
        names = list(harnesses)
    unknown = [n for n in names if n not in HARNESSES]
    if unknown:
        raise ValueError(f"unknown harness(es): {unknown}; available: {sorted(HARNESSES)}")
    if dry_run:
        plan = []
        for name in names:
            spec = HARNESSES[name]
            from distr.core.harness.overlays import overlay_path

            plan.append({"harness": name, "config_path": str(_harness_config_path(name, base, home_dir)),
                         "config_format": spec["format"], "hooks": bool(spec.get("hooks")),
                         "skills_dir": str((home_dir if spec["scope"] == "home" else base) / spec["skills_dir"]),
                         "overlay_path": str(overlay_path(name, base, home_dir)),
                         "capabilities": spec["capabilities"]})
        return {"dry_run": True, "root": str(base), "home": str(home_dir), "profile": profile, "plan": plan}

    installed: dict[str, Any] = {}
    skills: dict[str, str] = {}
    overlays: dict[str, str] = {}
    from distr.core.harness.overlays import apply_overlay
    from distr.core.harness.tree import DEFAULT_TREE

    for name in names:
        installed[name] = _merge_harness_config(name, base, home_dir, profile, force=force)
        skills[name] = str(_write_router_skill(base, home_dir, name))
        overlays[name] = str(apply_overlay(name, DEFAULT_TREE, base, home_dir)["path"])
    manifest_path = base / MANIFEST_REL
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    prior = {}
    if manifest_path.is_file():
        try:
            prior = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            prior = {}
    harness_map = dict(prior.get("harnesses") or {}) if isinstance(prior.get("harnesses"), dict) else {}
    for name in names:
        harness_map[name] = {
            "config_path": installed[name]["config_path"],
            "skills": skills[name],
            "overlay": overlays.get(name, ""),
            "capabilities": HARNESSES[name]["capabilities"],
            "hook": installed[name].get("hook"),
            "wired_at": _now(),
        }
    manifest = {
        "schema": 1,
        "root": str(base),
        "profile": profile,
        "mcp_server": "python -m distr.core.mcp_server",
        "capabilities": ["skills", "graph", "policy", "telemetry", "recursion", "library", "overlay"],
        "harnesses": harness_map,
        "installed_at": _now(),
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return {"dry_run": False, "root": str(base), "home": str(home_dir), "profile": profile,
            "harnesses": installed, "skills": skills, "overlays": overlays,
            "manifest_path": str(manifest_path), "harness_count": len(harness_map)}


def verify_substrate(
    root: str | Path,
    harnesses: list[str] | None = None,
    *,
    home: str | Path | None = None,
) -> dict[str, Any]:
    """Verify every wired harness config carries the decisions MCP entry (+ hook, + router skill)."""
    base = Path(root).expanduser().resolve()
    home_dir = Path(home).expanduser().resolve() if home else Path.home()
    manifest_path = base / MANIFEST_REL
    manifest = {}
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            manifest = {}
    names = list(harnesses or (manifest.get("harnesses") or {}).keys() or ["cursor", "claude-code", "codex"])
    checks: dict[str, Any] = {}
    all_ok = True
    from distr.core.harness.overlays import verify_overlay
    for name in names:
        if name not in HARNESSES:
            checks[name] = {"ok": False, "error": "unknown harness"}
            all_ok = False
            continue
        spec = HARNESSES[name]
        path = _harness_config_path(name, base, home_dir)
        config_ok = False
        detail = ""
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            if spec["format"] == "codex-toml":
                try:
                    tomllib.loads(text)
                    config_ok = "[mcp_servers.decisions]" in text
                except Exception as exc:  # noqa: BLE001
                    detail = f"toml parse failed: {exc}"
            else:
                try:
                    data = json.loads(text)
                    config_ok = isinstance((data.get("mcpServers") or {}).get("decisions"), dict)
                except Exception as exc:  # noqa: BLE001
                    detail = f"json parse failed: {exc}"
        else:
            detail = "config missing"
        hook_ok = True
        if spec.get("hooks"):
            settings_path = base / spec["settings_path"]
            hook_ok = settings_path.is_file() and "hook_check" in settings_path.read_text(encoding="utf-8")
        skill_path = (home_dir if spec["scope"] == "home" else base) / spec["skills_dir"] / ROUTER_SKILL_NAME / "SKILL.md"
        skill_ok = skill_path.is_file()
        recursion_ok = False
        if skill_ok:
            skill_text = skill_path.read_text(encoding="utf-8", errors="replace")
            recursion_ok = "decisions_harness_improve" in skill_text and "harness run" in skill_text
        ov = verify_overlay(name, base, home_dir)
        overlay_ok = bool(ov.get("ok"))
        ok = config_ok and hook_ok and skill_ok and recursion_ok and overlay_ok
        checks[name] = {"ok": ok, "config_ok": config_ok, "hook_ok": hook_ok,
                        "skill_ok": skill_ok, "recursion_ok": recursion_ok,
                        "overlay_ok": overlay_ok, "overlay_path": ov.get("path"),
                        "config_path": str(path), "detail": detail}
        all_ok = all_ok and ok
    return {"ok": all_ok, "root": str(base), "manifest": str(manifest_path),
            "harnesses": checks, "harness_count": len(checks),
            "capabilities": manifest.get("capabilities") or ["skills", "graph", "policy", "telemetry",
                                                              "recursion", "library", "overlay"]}


def substrate_status(root: str | Path, *, home: str | Path | None = None) -> dict[str, Any]:
    base = Path(root).expanduser().resolve()
    manifest_path = base / MANIFEST_REL
    manifest = {}
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            manifest = {}
    verification = verify_substrate(base, home=home) if manifest else {"ok": False, "harnesses": {}}
    return {
        "root": str(base),
        "wired": sorted((manifest.get("harnesses") or {}).keys()),
        "manifest_path": str(manifest_path) if manifest_path.is_file() else "",
        "profile": manifest.get("profile"),
        "capabilities": manifest.get("capabilities") or [],
        "verification": verification,
    }
