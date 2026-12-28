"""Small, fail-open bridge between Decisions routing and Laya's MCP server."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from distr.core.mcp.config import (
    MCPConfigDocument,
    MCPServerConfig,
    load_mcp_config,
    save_mcp_config,
)

LAYA_VERSION = "0.3.23"
LAYA_ENV = Path.home() / ".virtualenvs" / "laya"
LAYA_PYTHON = LAYA_ENV / "bin" / "python"
LAYA_SERVER = "laya"
VALID_MODES = {"off", "auto", "prefer"}


def _server(mode: str) -> MCPServerConfig:
    return MCPServerConfig(
        name=LAYA_SERVER,
        enabled=mode != "off",
        transport="stdio",
        command=(str(LAYA_PYTHON), "-m", "laya.mcp.server"),
        env=frozenset(
            {
                ("DECISIONS_LAYA_MODE", mode),
                # MPS retains a large GPU allocation pool for this small router.
                # CPU keeps the same checkpoints without that persistent pool.
                ("LAYA_DEVICE", "cpu"),
                ("LAYA_PRELOAD", os.environ.get("DECISIONS_LAYA_PRELOAD", "0").strip() or "0"),
                ("LAYA_REVISION", "reviewed"),
            }
        ),
    )


def get_mode() -> str:
    server = load_mcp_config().by_name().get(LAYA_SERVER)
    if not server:
        return "off"
    mode = dict(server.env).get("DECISIONS_LAYA_MODE", "auto")
    return mode if server.enabled and mode in VALID_MODES else "off"


def set_mode(mode: str) -> str:
    mode = str(mode or "off").strip().lower()
    if mode not in VALID_MODES:
        raise ValueError("Laya mode must be off, auto, or prefer")
    doc = load_mcp_config()
    servers = [item for item in doc.servers if item.name != LAYA_SERVER]
    servers.append(_server(mode))
    save_mcp_config(MCPConfigDocument(servers=tuple(servers)))
    return mode


def _package_version() -> str:
    if not LAYA_PYTHON.is_file():
        return ""
    result = subprocess.run(
        [str(LAYA_PYTHON), "-c", "import importlib.metadata; print(importlib.metadata.version('laya'))"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def status() -> dict[str, Any]:
    doc = load_mcp_config()
    server = doc.by_name().get(LAYA_SERVER)
    registered = server is not None
    connected = False
    try:
        from distr.core.mcp.runtime import get_mcp_hub

        hub = get_mcp_hub()
        connected = bool(hub and hub.is_connected(LAYA_SERVER))
    except Exception:
        pass
    version = _package_version()
    return {
        "installed": bool(version),
        "version": version,
        "reviewed_version": LAYA_VERSION,
        "environment": str(LAYA_ENV),
        "mode": get_mode(),
        "registered": registered,
        "connected": connected,
        "device": dict(server.env).get("LAYA_DEVICE", "auto") if server else "cpu",
    }


def install() -> dict[str, Any]:
    LAYA_ENV.parent.mkdir(parents=True, exist_ok=True)
    if not LAYA_PYTHON.is_file():
        subprocess.run([sys.executable, "-m", "venv", str(LAYA_ENV)], check=True, timeout=180)
    subprocess.run(
        [
            str(LAYA_PYTHON),
            "-m",
            "pip",
            "install",
            "--upgrade",
            f"laya[mcp]=={LAYA_VERSION}",
        ],
        check=True,
        timeout=1200,
    )
    if get_mode() == "off":
        set_mode("auto")
    return status()


def remove() -> dict[str, Any]:
    set_mode("off")
    expected_parent = (Path.home() / ".virtualenvs").resolve()
    target = LAYA_ENV.resolve()
    if target.parent != expected_parent or target.name != "laya":
        raise RuntimeError("Refusing to remove an unexpected environment path")
    if target.exists():
        shutil.rmtree(target)
    return status()


def _decode_tool_result(result: dict[str, Any]) -> dict[str, Any]:
    def _unwrap(payload: dict[str, Any]) -> dict[str, Any]:
        wrapped = payload.get("result")
        if isinstance(wrapped, str):
            try:
                decoded = json.loads(wrapped)
            except json.JSONDecodeError:
                return payload
            if isinstance(decoded, dict):
                return decoded
        return payload

    if result.get("isError"):
        raise RuntimeError("Laya MCP tool returned an error")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return _unwrap(structured)
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            decoded = json.loads(str(item.get("text") or "{}"))
            if isinstance(decoded, dict):
                return _unwrap(decoded)
    raise RuntimeError("Laya MCP tool returned no JSON result")


def call_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _package_version():
        raise RuntimeError("Laya is not installed")
    from distr.core.mcp.runtime import get_mcp_hub, init_mcp_stack

    if get_mcp_hub() is None:
        init_mcp_stack()
    hub = get_mcp_hub()
    if hub is None:
        raise RuntimeError("MCP runtime is unavailable")
    hub.load_and_apply()
    return _decode_tool_result(hub.call_tool(LAYA_SERVER, name, arguments or {}))


def assess_request(request: str) -> dict[str, Any]:
    result = call_tool(
        "laya_preset",
        {"preset": "model_router", "state": {"request": request}},
    )
    answers = result.get("answers") or {}
    difficulty = answers.get("difficulty") or {}
    domain = answers.get("domain") or {}
    needs_tools = answers.get("needs_tools") or {}
    sensitive = answers.get("is_sensitive") or {}
    score = float(difficulty.get("score", 1.5))
    complexity = "low" if score < 0.75 else "high" if score >= 2.25 else "medium"
    confidence = min(
        float(item.get("answer_confidence", item.get("confidence", 0.0)))
        for item in (difficulty, domain, needs_tools, sensitive)
    )
    return {
        "complexity": complexity,
        "difficulty": score,
        "domain": str(domain.get("choice") or ""),
        "needs_tools": float(needs_tools.get("noul", 0.0)) >= 0.5,
        "is_sensitive": float(sensitive.get("noul", 0.0)) >= 0.5,
        "confidence": confidence,
        "latency_ms": result.get("latency_ms"),
        "routing": result.get("routing") or {},
    }


def assess_discussion(context: dict[str, Any]) -> dict[str, Any]:
    repositories = list(context.get("repositories") or [])[:16]
    repository_choices = {
        "none": "No repository context is required.",
        "all": "Evidence may be needed from more than one registered repository.",
        "unknown": "The relevant repository cannot be identified from the discussion context.",
    }
    repository_labels = {"none": "none", "all": "all", "unknown": "unknown"}
    for index, repository in enumerate(repositories, 1):
        key = f"repository_{index}"
        name = str(repository.get("name") or key)[:80]
        repository_choices[key] = f"Only the repository named {name}: {str(repository.get('purpose') or '')[:160]}"
        repository_labels[key] = name
    questions = {
        "scope": {
            "type": "choice",
            "instructions": "Classify the new message only against the supplied ticket and project context.",
            "criteria": {
                "in_scope": "Directly advances, clarifies, or reports on the existing ticket.",
                "ambiguous": "Could be relevant but needs a focused clarification question.",
                "rescope": "Materially expands the existing ticket's accepted work.",
                "new_ticket": "A separate useful work item that should be proposed as another ticket.",
                "unrelated": "Not relevant to the ticket or project, including recipes or general chat.",
            },
        },
        "needs_repository_context": {
            "type": "noul",
            "instructions": "Would a safe, grounded answer require reading registered repository content?",
        },
        "reply_policy": {
            "type": "choice",
            "instructions": "Choose whether the AI should remain silent, respond, or warn that the request is outside scope.",
            "criteria": {
                "silent": "No useful AI response is needed for this human coordination message.",
                "respond": "A scoped answer or clarification would be useful.",
                "scope_warning": "The request needs an out-of-scope warning or separate-ticket proposal.",
            },
        },
        "needs_full_model_review": {
            "type": "noul",
            "instructions": "Should the configured discussion model review this instead of trusting this fast classification alone?",
        },
        "risk_level": {
            "type": "score",
            "instructions": "Rate the risk of acting on this classification without human or full-model review.",
            "criteria": [
                "No action and negligible risk.",
                "Low-risk discussion guidance.",
                "Moderate ambiguity or scope impact.",
                "High scope, security, billing, or production impact.",
                "Critical destructive, credential, privacy, or production risk.",
            ],
        },
        "target_repository_group": {
            "type": "choice",
            "instructions": "If repository context is needed, identify the smallest relevant repository group.",
            "criteria": repository_choices,
        },
    }
    result = call_tool(
        "laya_predict",
        {
            "state": {"ticket_discussion": context},
            "questions": questions,
            "model": "auto",
            "task": "typed_decisions",
            "min_confidence": 0.65,
        },
    )
    answers = result.get("answers") or {}
    confidence_by_question = {
        name: float(answer.get("answer_confidence", answer.get("confidence", 0.0)))
        for name, answer in answers.items()
        if isinstance(answer, dict)
    }
    confidence = min(confidence_by_question.values(), default=0.0)
    repository_key = str((answers.get("target_repository_group") or {}).get("choice") or "unknown")
    predicted_full_review = float((answers.get("needs_full_model_review") or {}).get("noul", 1.0)) >= 0.5
    return {
        "status": "complete",
        "version": LAYA_VERSION,
        "scope": str((answers.get("scope") or {}).get("choice") or "ambiguous"),
        "needs_repository_context": float((answers.get("needs_repository_context") or {}).get("noul", 1.0)) >= 0.5,
        "reply_policy": str((answers.get("reply_policy") or {}).get("choice") or "respond"),
        "needs_full_model_review": predicted_full_review or confidence < 0.65,
        "risk_level": max(0, min(4, round(float((answers.get("risk_level") or {}).get("score", 4))))),
        "target_repository_group": repository_labels.get(repository_key, "unknown"),
        "confidence": confidence,
        "qualified_for_routing": confidence >= 0.80,
        "question_confidence": confidence_by_question,
        "latency_ms": round(float(result.get("latency_ms") or 0)),
        "routing": result.get("routing") or {},
    }


def classify_execution_tier(
    assessment: dict[str, Any] | None = None,
    *,
    complexity: str | None = None,
    file_count_hint: int = 0,
    is_sensitive: bool | None = None,
    trust_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Map Laya/heuristic assessment + Earned Autonomy profile into 5 explicit tiers (T0-T4).

    T0: deterministic local tools (0 LLM tokens)
    T1: fast single-shot model (no worktree overhead)
    T2: sandboxed builder in WarmWorktreePool + auto-verify
    T3: architect -> builder -> blind adversarial verifier
    T4: full sharded parallel swarm with shared blackboard + merge arbiter
    """
    data = assessment if isinstance(assessment, dict) else {}
    comp = str(complexity or data.get("complexity") or "medium").strip().lower()
    raw_diff = data.get("difficulty")
    if raw_diff is None:
        score = 0.5 if comp == "low" else 2.3 if comp == "high" else 1.4
    else:
        try:
            score = float(raw_diff)
        except (TypeError, ValueError):
            score = 1.4

    sensitive = bool(data.get("is_sensitive", False)) if is_sensitive is None else bool(is_sensitive)
    needs_tools = bool(data.get("needs_tools", True))
    files = max(0, int(file_count_hint or 0))
    profile = trust_profile if isinstance(trust_profile, dict) else {}
    autonomy_mode = str(profile.get("autonomy_mode") or "").strip().lower()
    trust_score = profile.get("score")

    if score < 0.35 and not needs_tools and not sensitive and files <= 1:
        tier = "T0"
        label = "deterministic_local"
        swarm_size = 0
        use_worktree = False
        require_blind = False
        use_blackboard = False
        reason = "Low-difficulty non-mutating request eligible for deterministic local tools."
    elif score >= 2.6 or files >= 6:
        tier = "T4"
        label = "sharded_swarm"
        swarm_size = min(6, max(3, (files // 2) if files >= 6 else 4))
        use_worktree = True
        require_blind = True
        use_blackboard = True
        reason = "High complexity or broad multi-file scope warrants a sharded parallel swarm."
    elif sensitive or score >= 1.85 or comp == "high":
        tier = "T3"
        label = "adversarial_verified"
        swarm_size = 2
        use_worktree = True
        require_blind = True
        use_blackboard = False
        reason = "Sensitive or high-complexity work requires isolated execution and blind verification."
    elif score < 0.9 or comp == "low":
        tier = "T1"
        label = "fast_single_shot"
        swarm_size = 1
        use_worktree = False
        require_blind = False
        use_blackboard = False
        reason = "Scoped low-complexity task routed to fast single-shot execution."
    else:
        tier = "T2"
        label = "sandboxed_builder"
        swarm_size = 1
        use_worktree = True
        require_blind = False
        use_blackboard = False
        reason = "Standard engineering task routed to a pre-warmed sandboxed worktree."

    # Earned Autonomy closed-loop adjustments
    if autonomy_mode == "strict" and isinstance(trust_score, (int, float)) and trust_score < 70:
        if tier == "T1":
            tier = "T2"
            label = "sandboxed_builder"
            use_worktree = True
            reason = f"Ratcheted T1->T2 due to low earned autonomy score ({trust_score})."
        if tier in {"T2", "T3", "T4"}:
            require_blind = True
    elif (
        autonomy_mode == "streamlined"
        and isinstance(trust_score, (int, float))
        and trust_score >= 90
        and not sensitive
        and tier == "T2"
        and files <= 2
    ):
        tier = "T1"
        label = "fast_single_shot"
        use_worktree = False
        reason = f"Streamlined T2->T1 via high earned autonomy score ({trust_score})."

    return {
        "tier": tier,
        "label": label,
        "difficulty": round(score, 3),
        "is_sensitive": sensitive,
        "recommended_swarm_size": swarm_size,
        "use_worktree": use_worktree,
        "require_blind_verifier": require_blind,
        "use_swarm_blackboard": use_blackboard,
        "reason": reason,
    }


def warm_laya_async() -> bool:
    """Best-effort background warmup of the Laya MCP server when enabled."""
    if get_mode() == "off" or not _package_version():
        return False

    def _warm() -> None:
        try:
            call_tool("laya_status")
        except Exception:
            pass

    threading.Thread(target=_warm, name="LayaWarmup", daemon=True).start()
    return True


def test_integration() -> dict[str, Any]:
    from distr.core.mcp.runtime import get_mcp_hub

    health = call_tool("laya_status")
    hub = get_mcp_hub()
    tools = [item.get("name") for item in (hub.list_tools(LAYA_SERVER) if hub else [])]
    assessment = assess_request("Refactor a production service and verify the deployment safely.")
    return {"status": health, "tools": tools, "assessment": assessment}
