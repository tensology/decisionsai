"""Agent-aware DecisionsAI CLI (``decisions``).

One entry point for the harness surfaces with a stable contract:

  * every subcommand supports ``--json`` (a single JSON object on stdout)
  * mutating subcommands support ``--dry-run`` (compute the plan, mutate nothing)
  * exit codes: 0 = success / allowed, 1 = findings / refusal / negative result, 2 = usage/error
  * flags may appear anywhere on the command line

Groups: skills, mcp, graph, drift, design, revert, context, policy, ecc.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_USAGE = 2


class UsageError(RuntimeError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise UsageError(message)


def _extract_globals(argv: list[str]) -> tuple[list[str], bool, bool]:
    as_json = False
    dry_run = False
    rest: list[str] = []
    for arg in argv:
        if arg == "--json":
            as_json = True
        elif arg == "--dry-run":
            dry_run = True
        else:
            rest.append(arg)
    return rest, as_json, dry_run


def _parser() -> _Parser:
    parser = _Parser(prog="decisions", description="DecisionsAI agent-aware CLI")
    sub = parser.add_subparsers(dest="group", required=True)

    skills = sub.add_parser("skills")
    skills_sub = skills.add_subparsers(dest="action", required=True)
    p = skills_sub.add_parser("list")
    p.add_argument("--limit", type=int, default=50)
    p_doc = skills_sub.add_parser("doctor")
    p_doc.add_argument("--verify-pack", dest="verify_pack", nargs="?", const="all", default=None,
                       help="Also verify installed packs in --root")
    p_doc.add_argument("--root", default=".")
    p = skills_sub.add_parser("find")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=5)
    p = skills_sub.add_parser("update")
    p.add_argument("skill_id", nargs="?", default="")
    p.add_argument("--all", action="store_true")
    skills_sub.add_parser("ecc-audit")

    mcp = sub.add_parser("mcp")
    mcp_sub = mcp.add_subparsers(dest="action", required=True)
    p = mcp_sub.add_parser("list")
    p.add_argument("--profile", default="default")
    mcp_sub.add_parser("inspect")

    graph = sub.add_parser("graph")
    graph_sub = graph.add_subparsers(dest="action", required=True)
    p = graph_sub.add_parser("index")
    p.add_argument("--root", default=".")
    p.add_argument("--full", action="store_true")
    p = graph_sub.add_parser("explore")
    p.add_argument("query")
    p.add_argument("--root", default=".")
    p.add_argument("--limit", type=int, default=6)
    p = graph_sub.add_parser("node")
    p.add_argument("symbol")
    p.add_argument("--root", default=".")
    p = graph_sub.add_parser("blast-radius")
    p.add_argument("symbol")
    p.add_argument("--root", default=".")
    p = graph_sub.add_parser("stats")
    p.add_argument("--root", default=".")
    for command in ("project-index", "impact", "gaps", "evidence"):
        p = graph_sub.add_parser(command)
        p.add_argument("--project-id", required=True, type=int)
        p.add_argument("--root", default=".")
        if command == "impact":
            p.add_argument("subjects", nargs="+", help="e.g. field:Customer.email")
        if command == "evidence":
            p.add_argument("digest")

    drift = sub.add_parser("drift")
    drift.add_argument("root", nargs="?", default=".")
    drift.add_argument("--cards", default="")
    drift.add_argument("--create-cards", action="store_true")

    design = sub.add_parser("design")
    design_sub = design.add_subparsers(dest="action", required=True)
    p = design_sub.add_parser("lint")
    p.add_argument("path")
    p = design_sub.add_parser("diff")
    p.add_argument("before")
    p.add_argument("after")
    p = design_sub.add_parser("export")
    p.add_argument("design_md")
    p.add_argument("--out", default="design/exports")
    design_sub.add_parser("check-studio")
    p = design_sub.add_parser("gate")
    p.add_argument("--design", default="design/DESIGN.md")
    p.add_argument("--changed", required=True)
    p = design_sub.add_parser("fix")
    p.add_argument("path")
    p.add_argument("--write", action="store_true")
    p = design_sub.add_parser("capture")
    p.add_argument("target")
    p.add_argument("--out", required=True)
    p.add_argument("--name", default="")
    p = design_sub.add_parser("visual-diff")
    p.add_argument("before")
    p.add_argument("after")
    p.add_argument("--label", default="change")
    p.add_argument("--out", default="")

    revert = sub.add_parser("revert")
    revert_sub = revert.add_subparsers(dest="action", required=True)
    p = revert_sub.add_parser("run")
    p.add_argument("card")
    p.add_argument("--root", default=".")
    p.add_argument("--strategy", default="safe")
    p.add_argument("--test-command", default="")
    p = revert_sub.add_parser("list")
    p.add_argument("--root", default=".")
    p = revert_sub.add_parser("plan")
    p.add_argument("card")
    p.add_argument("--root", default=".")
    p.add_argument("--strategy", default="safe")

    context = sub.add_parser("context")
    context_sub = context.add_subparsers(dest="action", required=True)
    p = context_sub.add_parser("index")
    p.add_argument("--root", default=".")
    p = context_sub.add_parser("check")
    p.add_argument("--root", default=".")

    policy = sub.add_parser("policy")
    policy_sub = policy.add_subparsers(dest="action", required=True)
    p = policy_sub.add_parser("check")
    p.add_argument("--tool", required=True)
    p.add_argument("--mode", default="default")
    p.add_argument("--args", default="{}")
    p.add_argument("--non-interactive", dest="non_interactive", action="store_true")
    policy_sub.add_parser("verify")

    ecc = sub.add_parser("ecc")
    ecc_sub = ecc.add_subparsers(dest="action", required=True)
    p = ecc_sub.add_parser("audit")
    p.add_argument("--limit", type=int, default=20)

    packs = sub.add_parser("packs")
    packs_sub = packs.add_subparsers(dest="action", required=True)
    packs_sub.add_parser("list")
    p = packs_sub.add_parser("verify")
    p.add_argument("pack_ref")
    p = packs_sub.add_parser("install")
    p.add_argument("pack_ref")
    p.add_argument("--root", default=".")
    p.add_argument("--force", action="store_true")
    p.add_argument("--allow-unsigned", dest="allow_unsigned", action="store_true")
    p = packs_sub.add_parser("sign")
    p.add_argument("pack_dir")
    p.add_argument("--publisher", default="decisionsai")
    p = packs_sub.add_parser("keygen")
    p.add_argument("--publisher", default="decisionsai")
    p.add_argument("--force", action="store_true")
    p = packs_sub.add_parser("rotate")
    p.add_argument("--publisher", default="decisionsai")
    p = packs_sub.add_parser("site")
    p.add_argument("--out", required=True)
    p = packs_sub.add_parser("doctor")
    p.add_argument("--root", default=".")

    harness = sub.add_parser("harness")
    harness_sub = harness.add_subparsers(dest="action", required=True)
    p = harness_sub.add_parser("run")
    p.add_argument("--adapter", default="routing")
    p.add_argument("--task-id", default="")
    p.add_argument("--mode", default="parallel")
    p.add_argument("--k", type=int, default=1)
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--root", default=".")
    p.add_argument("--out", default="")
    p = harness_sub.add_parser("sweep")
    p.add_argument("--adapter", default="all")
    p.add_argument("--domains", default="", help="comma list of domains (default all)")
    p.add_argument("--mode", default="parallel")
    p.add_argument("--k", type=int, default=1)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--root", default="")
    p.add_argument("--out", default="")
    p = harness_sub.add_parser("library")
    p.add_argument("--root", default="docs/release-evidence/2026-12-24-harness2/library")
    p.add_argument("--domain", default="")
    p.add_argument("--export", default="", help="export a library bundle to this path")
    p.add_argument("--merge", default="", help="merge a bundle or library directory into --into")
    p.add_argument("--into", default="", help="destination library root for --merge")
    p.add_argument("--export-signed", dest="export_signed", default="", help="signed bundle output path")
    p.add_argument("--merge-signed", dest="merge_signed", default="", help="verify+merge signed bundle")
    p.add_argument("--publisher", default="decisionsai")
    p = harness_sub.add_parser("contamination-check")
    p.add_argument("--text", default="")

    panel = sub.add_parser("panel")
    panel_sub = panel.add_subparsers(dest="action", required=True)
    p = panel_sub.add_parser("show")
    p.add_argument("--root", default="")

    profile = sub.add_parser("profile")
    profile_sub = profile.add_subparsers(dest="action", required=True)
    p = profile_sub.add_parser("show")
    p.add_argument("--profile", default="")
    p = profile_sub.add_parser("flywheel")
    p.add_argument("--root", default=".")
    p.add_argument("--json-out", default="")

    setup = sub.add_parser("setup")
    setup_sub = setup.add_subparsers(dest="action", required=True)
    p = setup_sub.add_parser("run")
    p.add_argument("--root", default=".")
    p.add_argument("--home", default="")
    p.add_argument("--harnesses", default="cursor,claude-code")
    p.add_argument("--packs", default="media-pack,cloud-ops-pack")
    p.add_argument("--profile", default="default")

    dhb = sub.add_parser("dhb")
    dhb_sub = dhb.add_subparsers(dest="action", required=True)
    dhb_sub.add_parser("list-tasks")
    dhb_sub.add_parser("latest")
    p = dhb_sub.add_parser("export-tasks")
    p.add_argument("--out", default="")
    p.add_argument("--with-recursion-template", dest="with_recursion_template", action="store_true")
    dhb_sub.add_parser("recursive")
    p = dhb_sub.add_parser("site")
    p.add_argument("--out", required=True)
    p = dhb_sub.add_parser("submit")
    p.add_argument("--file", required=True)
    p.add_argument("--harness", default="")
    p.add_argument("--model", default="")

    replay = sub.add_parser("replay")
    replay_sub = replay.add_subparsers(dest="action", required=True)
    replay_sub.add_parser("list")
    p = replay_sub.add_parser("run")
    p.add_argument("run_id")
    p.add_argument("--no-verify", dest="no_verify", action="store_true")
    p.add_argument("--no-tools", dest="no_tools", action="store_true")
    p = replay_sub.add_parser("timeline")
    p.add_argument("run_id")
    p = replay_sub.add_parser("diff")
    p.add_argument("run_id")

    fleet = sub.add_parser("fleet")
    fleet_sub = fleet.add_subparsers(dest="action", required=True)
    p = fleet_sub.add_parser("plan")
    p.add_argument("--root", default=".")
    p.add_argument("--cards", required=True)
    p.add_argument("--agents", type=int, default=10)
    p = fleet_sub.add_parser("run")
    p.add_argument("--root", default=".")
    p.add_argument("--cards", required=True)
    p.add_argument("--agents", type=int, default=10)
    p.add_argument("--test-command", default="")
    p.add_argument("--post-merge-command", default="")
    fleet_sub.add_parser("status")
    fleet_sub.add_parser("leases")

    judgment = sub.add_parser("judgment")
    judgment_sub = judgment.add_subparsers(dest="action", required=True)
    judgment_sub.add_parser("stats")
    p = judgment_sub.add_parser("retention")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--max-records", dest="max_records", type=int, default=10000)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--backup-to", dest="backup_to", default="")
    judgment_sub.add_parser("harvest")
    judgment_sub.add_parser("train")
    judgment_sub.add_parser("eval")
    p = judgment_sub.add_parser("route")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=3)
    p = judgment_sub.add_parser("export")
    p.add_argument("--dest", required=True)
    p.add_argument("--include-local-only", dest="include_local", action="store_true")

    factory = sub.add_parser("factory")
    factory_sub = factory.add_subparsers(dest="action", required=True)
    p = factory_sub.add_parser("run")
    p.add_argument("--root", default=".")
    factory_sub.add_parser("status")

    proof = sub.add_parser("proof")
    proof_sub = proof.add_subparsers(dest="action", required=True)
    p = proof_sub.add_parser("verify")
    p.add_argument("--file", required=True)
    p.add_argument("--root", default="")
    p.add_argument("--offline", action="store_true")
    proof_sub.add_parser("coverage")

    substrate = sub.add_parser("substrate")
    substrate_sub = substrate.add_subparsers(dest="action", required=True)
    p = substrate_sub.add_parser("status")
    p.add_argument("--root", default=".")
    p.add_argument("--home", default="")
    p = substrate_sub.add_parser("install")
    p.add_argument("--harnesses", default="auto", help="comma list or 'auto' to detect from project markers")
    p.add_argument("--root", default=".")
    p.add_argument("--home", default="")
    p.add_argument("--profile", default="default")
    p.add_argument("--force", action="store_true")
    p = substrate_sub.add_parser("verify")
    p.add_argument("--root", default=".")
    p.add_argument("--home", default="")

    ops = sub.add_parser("ops")
    ops_sub = ops.add_subparsers(dest="action", required=True)
    ops_sub.add_parser("status")
    ops_sub.add_parser("nightly")
    p = ops_sub.add_parser("cycle")
    p.add_argument("--root", default=".")
    p.add_argument("--json-out", default="")
    p = ops_sub.add_parser("schedule")
    p.add_argument("--hour", type=int, default=3)
    p.add_argument("--minute", type=int, default=0)
    p.add_argument("--write", action="store_true", help="write the plist (never auto-loads)")
    p.add_argument("--home", default="")
    return parser


# ------------------------------------------------------------------ handlers


def _handle_skills(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.skills import federation
    from distr.core.skills.catalog import load_registry
    from distr.core.skills.doctor import catalog_doctor, update_skill
    from distr.core.skills.router import route_skills

    if args.action == "list":
        rows = federation.federated_catalog()
        payload = [
            {"id": r.get("id"), "name": r.get("name"), "source": r.get("source"), "origin": r.get("origin"),
             "tier": r.get("tier"), "category": r.get("category"), "hash": r.get("hash"),
             "proficiency": r.get("proficiency"), "publisher": r.get("publisher")}
            for r in rows[: max(1, int(args.limit))]
        ]
        return {"command": "skills.list", "total": len(rows), "count": len(payload), "skills": payload}, EXIT_OK
    if args.action == "find":
        hits = route_skills(args.query, limit=max(1, int(args.limit)))
        return {"command": "skills.find", "query": args.query,
                "hits": [h.to_dict() for h in hits]}, EXIT_OK
    if args.action == "doctor":
        result = catalog_doctor(check_hashes=True)
        payload = {"command": "skills.doctor", **{k: v for k, v in result.items() if k != "findings"},
                   "findings": result.get("findings", [])[:50]}
        ok = bool(result["passed"])
        verify_pack = getattr(args, "verify_pack", None)
        if verify_pack is not None:
            from distr.core.packs.pack import verify_installed_packs

            packs_check = verify_installed_packs(getattr(args, "root", ".") or ".")
            payload["packs"] = packs_check
            ok = ok and bool(packs_check.get("ok"))
        return payload, EXIT_OK if ok else EXIT_FINDINGS
    if args.action == "update":
        from distr.core.skills.importer import load_lock

        lock = load_lock(ROOT / "skills-lock.json")
        targets = [args.skill_id] if args.skill_id else sorted(lock["skills"].keys())
        if dry_run:
            plans = []
            for sid in targets:
                entry = lock["skills"].get(sid) or {}
                plans.append({"skill": sid, "locked": bool(entry),
                              "sourcePath": entry.get("sourcePath"), "localOverrides": bool(entry.get("localOverrides"))})
            return {"command": "skills.update", "dry_run": True, "would_update": len(plans),
                    "skills": plans[:50]}, EXIT_OK
        results = [update_skill(sid) for sid in targets]
        updated = sum(1 for r in results if r.get("updated"))
        skipped = [r for r in results if not r.get("updated") and "source-missing" not in str(r.get("reason"))]
        return {"command": "skills.update", "updated": updated, "total": len(results),
                "skipped": skipped[:20]}, EXIT_OK
    if args.action == "ecc-audit":
        from distr.core.skills.ecc_audit import audit_ecc

        report = audit_ecc(limit=int(args.limit), dry_run=dry_run, write=not dry_run)
        return {"command": "skills.ecc-audit", **report}, EXIT_OK
    raise UsageError(f"unknown skills action {args.action}")


def _handle_mcp(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.mcp_server.registry import load_registry, validate_handlers
    from distr.core.mcp_server.tools import NATIVE_TOOLS

    reg = load_registry(force=True)
    validate_handlers(reg, set(NATIVE_TOOLS))
    if args.action == "list":
        tools = reg.tools_for_profile(args.profile)
        return {"command": "mcp.list", "profile": args.profile, "count": len(tools),
                "tools": [t.to_inspect() | {"description": t.description} for t in tools]}, EXIT_OK
    if args.action == "inspect":
        return {"command": "mcp.inspect", **reg.inspect()}, EXIT_OK
    raise UsageError(f"unknown mcp action {args.action}")


def _handle_graph(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.codegraph import indexer, query

    if args.action in {"project-index", "impact", "gaps", "evidence"}:
        from distr.core.codegraph.project_graph import ProjectGraph
        from distr.core.codegraph.store import GraphStore
        header = {"command": "graph." + args.action, "project_id": args.project_id,
                  "root": str(Path(args.root).resolve())}
        if dry_run:
            return {**header, "dry_run": True}, EXIT_OK
        from distr.core.db import get_session
        from distr.core.db.projects import Project
        with get_session() as db:
            project = db.get(Project, args.project_id)
            if (not project or project.deleted_at or not project.folder_location or
                    Path(project.folder_location).resolve() != Path(args.root).resolve()):
                return {**header, "error": "Project does not own this workspace"}, EXIT_FINDINGS
        with GraphStore() as store:
            graph = ProjectGraph(args.root, args.project_id, store)
            if args.action == "project-index":
                result = graph.refresh()
            elif args.action == "impact":
                result = query.project_impact(graph, args.subjects)
            elif args.action == "gaps":
                result = graph.gaps()
            else:
                result = graph.evidence(args.digest)
            return {**header, **result}, EXIT_FINDINGS if result.get("requires_review") else EXIT_OK

    if args.action == "index":
        if dry_run:
            files = indexer.iter_source_files(args.root)
            return {"command": "graph.index", "dry_run": True, "root": str(Path(args.root).resolve()),
                    "files_found": len(files), "would_index": True}, EXIT_OK
        return {"command": "graph.index", **indexer.index_workspace(args.root, full=bool(args.full))}, EXIT_OK
    if args.action == "explore":
        result = query.explore(args.root, args.query, limit=int(args.limit))
        return {"command": "graph.explore", **result}, EXIT_OK if "error" not in result else EXIT_FINDINGS
    if args.action == "node":
        result = query.node(args.root, args.symbol)
        return {"command": "graph.node", **result}, EXIT_OK if "error" not in result else EXIT_FINDINGS
    if args.action == "blast-radius":
        result = query.blast_radius(args.root, args.symbol)
        return {"command": "graph.blast-radius", **result}, EXIT_OK if "error" not in result else EXIT_FINDINGS
    if args.action == "stats":
        return {"command": "graph.stats", **indexer.workspace_stats(args.root)}, EXIT_OK
    raise UsageError(f"unknown graph action {args.action}")


def _handle_drift(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.workflow.drift import drift

    cards = None
    if args.cards:
        try:
            raw = json.loads(Path(args.cards).read_text(encoding="utf-8"))
            cards = raw if isinstance(raw, list) else raw.get("cards")
        except Exception as exc:  # noqa: BLE001
            raise UsageError(f"cannot read cards file: {exc}")
    result = drift(args.root, cards=cards, create_cards=bool(args.create_cards), dry_run=dry_run)
    return {"command": "drift", **result}, EXIT_OK


def _handle_design(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.design import capture, diff, export, fix, gate, lint

    if args.action == "lint":
        result = lint.lint_design_md(args.path)
        return {"command": "design.lint", **result}, EXIT_OK if result["ok"] else EXIT_FINDINGS
    if args.action == "diff":
        result = diff.diff_files(args.before, args.after)
        return {"command": "design.diff", **result}, EXIT_FINDINGS if result["regression"] else EXIT_OK
    if args.action == "export":
        text = Path(args.design_md).read_text(encoding="utf-8")
        if dry_run:
            return {"command": "design.export", "dry_run": True, "out": args.out,
                    "bytes": {"tailwind": len(export.export_tailwind(text)),
                              "css_vars": len(export.export_css_vars(text)),
                              "dtcg": len(export.export_dtcg(text))}}, EXIT_OK
        result = export.export_all(text, args.out)
        return {"command": "design.export", **result}, EXIT_OK if result["validation"]["ok"] else EXIT_FINDINGS
    if args.action == "check-studio":
        findings = lint.studio_contract_findings(ROOT, None)
        ok = not any(f["severity"] == "error" for f in findings)
        return {"command": "design.check-studio", "ok": ok, "findings": findings}, EXIT_OK if ok else EXIT_FINDINGS
    if args.action == "gate":
        changed = Path(args.changed).read_text(encoding="utf-8")
        result = gate.evaluate_design_gate(changed, args.design, project_root=ROOT, receipt=not dry_run)
        return {"command": "design.gate", "dry_run": dry_run, **result}, EXIT_OK if result["ok"] else EXIT_FINDINGS
    if args.action == "fix":
        text = Path(args.path).read_text(encoding="utf-8")
        result = fix.fix_design_md(text)
        written = False
        if args.write and result["changed"] and not dry_run:
            Path(args.path).write_text(result["fixed_text"], encoding="utf-8")
            written = True
        return {"command": "design.fix", "dry_run": dry_run, "changed": result["changed"],
                "applied": result["applied"], "written": written}, EXIT_OK
    if args.action == "capture":
        if dry_run:
            return {"command": "design.capture", "dry_run": True, "source": args.target,
                    "out": args.out, "would_capture": True}, EXIT_OK
        result = capture.capture_chain(args.target, name=args.name, out_dir=args.out)
        return {"command": "design.capture", **{k: v for k, v in result.items() if k != "design_text"}}, \
            EXIT_OK if result["ok"] else EXIT_FINDINGS
    if args.action == "visual-diff":
        result = capture.visual_diff(Path(args.before).read_text(encoding="utf-8"),
                                     Path(args.after).read_text(encoding="utf-8"),
                                     label=args.label, out_dir=(None if dry_run else (args.out or None)))
        return {"command": "design.visual-diff", "dry_run": dry_run, **result}, EXIT_OK
    raise UsageError(f"unknown design action {args.action}")


def _handle_revert(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.workflow import revert as revert_mod

    if args.action == "list":
        return {"command": "revert.list", "tracks": revert_mod.list_tracks(args.root)}, EXIT_OK
    if args.action == "plan":
        try:
            plan = revert_mod.plan_revert(args.root, args.card, strategy=args.strategy)
        except revert_mod.RevertError as exc:
            return {"command": "revert.plan", "error": "refused", "message": str(exc)}, EXIT_FINDINGS
        return {"command": "revert.plan", **plan}, EXIT_OK
    if args.action == "run":
        test_command = args.test_command.split() if args.test_command else None
        try:
            result = revert_mod.revert_card(args.root, args.card, strategy=args.strategy,
                                            dry_run=dry_run, test_command=test_command)
        except revert_mod.RevertError as exc:
            return {"command": "revert.run", "dry_run": dry_run, "ok": False,
                    "error": "refused", "message": str(exc)}, EXIT_FINDINGS
        return {"command": "revert.run", **result}, EXIT_OK if result.get("ok") else EXIT_FINDINGS
    raise UsageError(f"unknown revert action {args.action}")


def _handle_context(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.harness.context_index import build_context_index, check_context_index

    if args.action == "index":
        result = build_context_index(args.root, dry_run=dry_run)
        return {"command": "context.index", **result}, EXIT_OK
    if args.action == "check":
        result = check_context_index(args.root)
        return {"command": "context.check", **result}, EXIT_OK if result["ok"] else EXIT_FINDINGS
    raise UsageError(f"unknown context action {args.action}")


def _handle_policy(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.trust.policy_engine import evaluate, load_engine, verify_integrity

    engine = load_engine()
    if args.action == "check":
        try:
            call_args = json.loads(args.args or "{}")
        except Exception as exc:  # noqa: BLE001
            raise UsageError(f"invalid --args JSON: {exc}")
        result = evaluate(engine, args.tool, call_args, mode=args.mode,
                          interactive=(not args.non_interactive))
        return {"command": "policy.check", **result}, EXIT_OK if result["decision"] == "allow" else EXIT_FINDINGS
    if args.action == "verify":
        state = verify_integrity(engine)
        return {"command": "policy.verify", "ok": bool(state.get("ok")), **state}, \
            EXIT_OK if state.get("ok") else EXIT_FINDINGS
    raise UsageError(f"unknown policy action {args.action}")


def _handle_ops(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.ops import continuous

    if args.action == "status":
        return {"command": "ops.status", **continuous.ops_status(ROOT)}, EXIT_OK
    if args.action == "nightly":
        if dry_run:
            result = continuous.run_nightly_ops(ROOT, dry_run=True)
            return {"command": "ops.nightly", **result}, EXIT_OK
        result = continuous.run_nightly_ops(ROOT, dry_run=False)
        return {"command": "ops.nightly", **result}, EXIT_FINDINGS if result.get("release_blocked") else EXIT_OK
    if args.action == "cycle":
        from distr.core.harness.cycle import run_cycle

        if dry_run:
            return {"command": "ops.cycle", "dry_run": True,
                    "would_run": ["collect_failures", "harvest_judgments", "train_local_model",
                                  "factory_gate", "recursion_sweep", "rejudge", "adoption_gate",
                                  "cycle_history"]}, EXIT_OK
        result = run_cycle(args.root, write_history=True)
        if getattr(args, "json_out", ""):
            out = Path(args.json_out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
            result["evidence"] = str(out)
        return {"command": "ops.cycle", **result}, EXIT_OK if result.get("ok") else EXIT_FINDINGS
    if args.action == "schedule":
        home = Path(args.home) if getattr(args, "home", "") else None
        result = continuous.install_schedule(ROOT, home=home, hour=int(args.hour), minute=int(args.minute),
                                             write=bool(getattr(args, "write", False)) and not dry_run)
        return {"command": "ops.schedule", "dry_run": dry_run, **result}, EXIT_OK
    raise UsageError(f"unknown ops action {args.action}")


def _handle_packs(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.packs.pack import (
        catalog_site,
        install_pack,
        list_packs,
        sign_pack,
        verify_installed_packs,
        verify_pack,
    )

    if args.action == "list":
        packs = list_packs()
        return {"command": "packs.list", "count": len(packs), "packs": packs}, EXIT_OK
    if args.action == "verify":
        from distr.core.packs.pack import _resolve_pack

        try:
            result = verify_pack(_resolve_pack(args.pack_ref))
        except FileNotFoundError as exc:
            return {"command": "packs.verify", "error": "pack_not_found", "message": str(exc)}, EXIT_FINDINGS
        return {"command": "packs.verify", **result}, EXIT_OK if result.get("ok") else EXIT_FINDINGS
    if args.action == "install":
        result = install_pack(args.pack_ref, args.root, force=bool(args.force),
                              allow_unsigned=bool(args.allow_unsigned), dry_run=dry_run)
        return {"command": "packs.install", "dry_run": dry_run, **result}, EXIT_OK if result.get("ok") else EXIT_FINDINGS
    if args.action == "sign":
        if dry_run:
            return {"command": "packs.sign", "dry_run": True, "pack_dir": args.pack_dir,
                    "would_sign": True}, EXIT_OK
        result = sign_pack(args.pack_dir, publisher=args.publisher)
        return {"command": "packs.sign", **result}, EXIT_OK
    if args.action == "keygen":
        if dry_run:
            return {"command": "packs.keygen", "dry_run": True, "publisher": args.publisher,
                    "would_generate": True}, EXIT_OK
        from distr.core.packs.pack import keygen

        result = keygen(args.publisher, force=bool(args.force))
        return {"command": "packs.keygen", **result}, EXIT_OK
    if args.action == "rotate":
        if dry_run:
            return {"command": "packs.rotate", "dry_run": True, "publisher": args.publisher,
                    "would_rotate": True}, EXIT_OK
        from distr.core.packs.pack import rotate_publisher_key

        result = rotate_publisher_key(args.publisher)
        return {"command": "packs.rotate", **result}, EXIT_OK
    if args.action == "site":
        if dry_run:
            return {"command": "packs.site", "dry_run": True, "out": args.out}, EXIT_OK
        return {"command": "packs.site", **catalog_site(args.out)}, EXIT_OK
    if args.action == "doctor":
        result = verify_installed_packs(args.root)
        return {"command": "packs.doctor", **result}, EXIT_OK if result.get("ok") else EXIT_FINDINGS
    raise UsageError(f"unknown packs action {args.action}")


def _handle_harness(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    if args.action == "sweep":
        from distr.core.harness.adapters import adapter_registry

        registry = adapter_registry()
        requested = [a.strip() for a in str(args.adapter or "all").split(",") if a.strip()]
        names = sorted(registry) if (not requested or "all" in requested) else requested
        if dry_run:
            doms = [d.strip() for d in str(getattr(args, "domains", "") or "").split(",") if d.strip()]
            selected_tasks = [t for n in names if n in registry for t in registry[n].tasks()
                              if not doms or t.domain in set(doms)]
            return {"command": "harness.sweep", "dry_run": True, "adapters": names,
                    "domains": doms,
                    "mode": args.mode, "k": int(args.k), "workers": int(args.workers),
                    "seed": int(args.seed),
                    "budget": {"R": 4 * int(args.k) * len(selected_tasks),
                               "tasks": len(selected_tasks)},
                    "scheduler": "fleet" if int(args.workers) > 1 else "threadpool",
                    "would_run": ["domain_leases", "Propose-Probe-Compose", "library", "runmark",
                                  "merge_auto_revert"]}, EXIT_OK
        from distr.core.harness.schedule import run_sweep

        try:
            doms = [d.strip() for d in str(getattr(args, "domains", "") or "").split(",") if d.strip()]
            result = run_sweep(adapter_names=None if (not requested or "all" in requested) else requested,
                               domains=doms or None,
                               mode=args.mode, k=int(args.k), workers=int(args.workers),
                               seed=int(args.seed), root=(args.root or None))
        except ValueError as exc:
            return {"command": "harness.sweep", "error": "sweep_invalid", "message": str(exc)}, EXIT_FINDINGS
        if getattr(args, "out", ""):
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
            result["evidence"] = str(out)
        return {"command": "harness.sweep", **result}, EXIT_OK if result.get("ok") else EXIT_FINDINGS
    if args.action == "run":
        k = int(getattr(args, "k", 1) or 1)
        adapter_name = str(getattr(args, "adapter", "routing") or "routing")
        if dry_run:
            return {"command": "harness.run", "dry_run": True, "adapter": adapter_name,
                    "task_id": args.task_id or "(default)", "mode": args.mode, "k": k,
                    "budget": {"R": 4 * k, "P": 3 * k},
                    "would_run": ["propose-probe-compose", "reflection_library", "runmark"]}, EXIT_OK
        from distr.core.harness.library import Library
        from distr.core.harness.recursion import ModelRoutingAdapter, record_reflection, run_recursion

        if adapter_name == "routing":
            adapter = ModelRoutingAdapter()
        else:
            from distr.core.harness.adapters import adapter_registry

            registry = adapter_registry()
            if adapter_name not in registry:
                return {"command": "harness.run", "error": "adapter_unavailable",
                        "message": f"adapter {adapter_name!r} unavailable; have {sorted(registry)}"}, EXIT_FINDINGS
            adapter = registry[adapter_name]
        if args.task_id:
            task = next((t for t in adapter.tasks() if t.task_id == args.task_id), None)
            if task is None:
                return {"command": "harness.run", "error": "task_not_found",
                        "message": f"no task {args.task_id!r} for adapter {adapter_name!r}"}, EXIT_FINDINGS
        else:
            task = adapter.tasks()[0]
        out = Path(args.out) if getattr(args, "out", "") else None
        drop_root = (out.parent / out.stem / "runs") if out else None
        result = run_recursion(adapter, task=task, mode=args.mode, k=k, workers=args.workers,
                               drop_root=drop_root)
        lib_root = (out.parent / out.stem / "library") if out else Path(args.root) / ".decisions" / "harness" / "library"
        result["library"] = record_reflection(result, lib_root, run_id=f"cli-{args.mode}-k{k}")
        if out:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
            result["evidence"] = str(out)
        return {"command": "harness.run", **result}, EXIT_OK if result.get("ok") else EXIT_FINDINGS
    if args.action == "library":
        from distr.core.harness.library import (Library, export_library, library_enabled,
                                                merge_library)

        root = Path(args.root)
        if getattr(args, "export", ""):
            result = export_library(root, args.export, domain=(args.domain or None), dry_run=dry_run)
            return {"command": "harness.library.export", "dry_run": dry_run, **result}, EXIT_OK
        if getattr(args, "export_signed", ""):
            if dry_run:
                return {"command": "harness.library.export-signed", "dry_run": True,
                        "out": args.export_signed, "publisher": args.publisher,
                        "would_sign": True}, EXIT_OK
            from distr.core.harness.library_sync import export_signed_library

            try:
                result = export_signed_library(root, args.export_signed, publisher=args.publisher,
                                               domain=(args.domain or None))
            except Exception as exc:  # noqa: BLE001
                return {"command": "harness.library.export-signed", "error": "signed_export_failed",
                        "message": str(exc)[:300]}, EXIT_FINDINGS
            return {"command": "harness.library.export-signed", **result}, EXIT_OK
        if getattr(args, "merge_signed", ""):
            into = getattr(args, "into", "") or str(root)
            if dry_run:
                return {"command": "harness.library.merge-signed", "dry_run": True,
                        "source": args.merge_signed, "into": into}, EXIT_OK
            from distr.core.harness.library_sync import merge_signed_bundle

            try:
                result = merge_signed_bundle(args.merge_signed, into)
            except ValueError as exc:
                return {"command": "harness.library.merge-signed", "error": "signed_bundle_rejected",
                        "message": str(exc)[:300]}, EXIT_FINDINGS
            return {"command": "harness.library.merge-signed", **result}, EXIT_OK
        if getattr(args, "merge", ""):
            into = getattr(args, "into", "") or str(root)
            try:
                result = merge_library(args.merge, into, dry_run=dry_run)
            except ValueError as exc:
                return {"command": "harness.library.merge", "dry_run": dry_run,
                        "error": "contamination_or_invalid", "message": str(exc)[:400]}, EXIT_FINDINGS
            return {"command": "harness.library.merge", "dry_run": dry_run, **result}, EXIT_OK
        domains = [args.domain] if getattr(args, "domain", "") else sorted(
            p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
        entries = {}
        for dom in domains:
            lib = Library(root, dom)
            entries[dom] = {"index": str(lib.index) if lib.exists() else "",
                            "entries": lib.entries()}
        return {"command": "harness.library", "root": str(root),
                "enabled": library_enabled(), "domains": entries,
                "entry_count": sum(len(v["entries"]) for v in entries.values())}, EXIT_OK
    if args.action == "contamination-check":
        from distr.core.harness.contamination import find_verdict_marker

        marker = find_verdict_marker(getattr(args, "text", ""))
        clean = marker is None
        return {"command": "harness.contamination-check", "clean": clean, "marker": marker,
                "verdict": "clean" if clean else "contaminated"}, EXIT_OK if clean else EXIT_FINDINGS
    raise UsageError(f"unknown harness action {args.action}")


def _handle_panel(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.harness.panel import panel_data

    if args.action == "show":
        return {"command": "panel.show", **panel_data(args.root or None)}, EXIT_OK
    raise UsageError(f"unknown panel action {args.action}")


def _handle_profile(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.harness.profile import profile_settings

    if args.action == "show":
        explicit = args.profile or None
        return {"command": "profile.show", **profile_settings(explicit)}, EXIT_OK
    if args.action == "flywheel":
        if dry_run:
            return {"command": "profile.flywheel", "dry_run": True,
                    "would_run": ["harvest_judgments", "train_local_model", "factory_dry_run",
                                  "dhb_summary", "ops_status"]}, EXIT_OK
        from distr.core.harness.flywheel import run_flywheel

        result = run_flywheel(root=args.root, json_out=(args.json_out or None))
        return {"command": "profile.flywheel", **result}, EXIT_OK if result.get("ok") else EXIT_FINDINGS
    raise UsageError(f"unknown profile action {args.action}")


def _handle_setup(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.packs.pack import install_wizard

    harnesses = [h.strip() for h in str(getattr(args, "harnesses", "") or "").split(",") if h.strip()]
    packs = [p.strip() for p in str(getattr(args, "packs", "") or "").split(",") if p.strip()]
    result = install_wizard(args.root, harnesses=harnesses, packs=packs,
                            home=(args.home or None), profile=args.profile, dry_run=dry_run)
    return {"command": "setup.run", "dry_run": dry_run, **result}, EXIT_OK if result.get("ok") else EXIT_FINDINGS


def _handle_dhb(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.evals import dhb

    if args.action == "list-tasks":
        tasks = dhb.list_tasks()
        return {"command": "dhb.list-tasks", "tasks": tasks, "count": len(tasks),
                "repos": sorted({t["repo"] for t in tasks})}, EXIT_OK
    if args.action == "export-tasks":
        out = Path(args.out) if getattr(args, "out", "") else (dhb.REPORT_DIR / "dhb-tasks.json")
        template = bool(getattr(args, "with_recursion_template", False))
        if dry_run:
            return {"command": "dhb.export-tasks", "dry_run": True, "out": str(out),
                    "tasks": len(dhb.TASK_SUITE),
                    "with_recursion_template": template}, EXIT_OK
        result = dhb.export_task_suite(out, with_recursion_template=template)
        return {"command": "dhb.export-tasks", **result}, EXIT_OK
    if args.action == "site":
        if dry_run:
            return {"command": "dhb.site", "dry_run": True, "out": args.out,
                    "would_write": ["index.html", "leaderboard.json"]}, EXIT_OK
        result = dhb.export_leaderboard_site(args.out)
        return {"command": "dhb.site", "dry_run": False, **result}, EXIT_OK
    if args.action == "recursive":
        if dry_run:
            return {"command": "dhb.recursive", "dry_run": True, "tasks": len(dhb.TASK_SUITE),
                    "would_run": ["recursion_routing_tasks", "grade_external_submission"]}, EXIT_OK
        result = dhb.build_recursive_decisionsai_submission(save=True)
        return {"command": "dhb.recursive", "dry_run": False,
                "ok": result.get("ok"), "row": result.get("row"),
                "error": result.get("error")}, EXIT_OK if result.get("ok") else EXIT_FINDINGS
    if args.action == "submit":
        try:
            submission = json.loads(Path(args.file).read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            return {"command": "dhb.submit", "error": "submission_unreadable", "message": str(exc)}, EXIT_FINDINGS
        if dry_run:
            by_id = submission.get("results") if isinstance(submission, dict) else {}
            count = len(by_id) if isinstance(by_id, (list, dict)) else 0
            return {"command": "dhb.submit", "dry_run": True, "file": args.file,
                    "would_grade": count, "tasks": len(dhb.TASK_SUITE)}, EXIT_OK
        result = dhb.grade_external_submission(submission, harness=(args.harness or None),
                                               model=(args.model or None))
        if not result.get("ok"):
            return {"command": "dhb.submit", **result}, EXIT_FINDINGS
        return {"command": "dhb.submit", "dry_run": False, **result}, EXIT_OK
    if args.action == "latest":
        report = dhb.latest_report()
        if report is None:
            return {"command": "dhb.latest", "available": False, "leaderboard": []}, EXIT_OK
        return {"command": "dhb.latest", "available": True, "date": report.get("date"),
                "version": report.get("version"), "ok": report.get("ok"),
                "reproducibility": report.get("reproducibility"),
                "leaderboard": report.get("leaderboard"),
                "external_rows": report.get("external_rows", 0),
                "thresholds": report.get("thresholds")}, EXIT_OK
    raise UsageError(f"unknown dhb action {args.action}")


def _handle_replay(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.state_store import RunNotFound, list_runs, replay_run, run_diff, run_timeline

    if args.action == "list":
        runs = list_runs()
        return {"command": "replay.list", "runs": runs, "count": len(runs)}, EXIT_OK
    try:
        if args.action == "timeline":
            return {"command": "replay.timeline", **run_timeline(args.run_id)}, EXIT_OK
        if args.action == "diff":
            return {"command": "replay.diff", **run_diff(args.run_id)}, EXIT_OK
        if args.action == "run":
            if dry_run:
                from distr.core.state_store.recorder import load_run

                run = load_run(args.run_id)
                return {"command": "replay.run", "dry_run": True, "run_id": run["run_id"],
                        "tool_calls": run.get("tool_calls"), "verifies": run.get("verifies"),
                        "would_replay": True}, EXIT_OK
            result = replay_run(args.run_id, execute_verify=not args.no_verify,
                                execute_tools=not args.no_tools)
            return {"command": "replay.run", "dry_run": False, **result},                 EXIT_OK if result["fidelity"] >= 0.99 else EXIT_FINDINGS
    except RunNotFound as exc:
        return {"command": "replay", "error": "run_not_found", "message": str(exc),
                "dry_run": dry_run}, EXIT_FINDINGS
    raise UsageError(f"unknown replay action {args.action}")


def _fleet_cards(path: str) -> list[dict[str, Any]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    cards = raw if isinstance(raw, list) else raw.get("cards")
    if not isinstance(cards, list):
        raise UsageError("cards file must be a JSON list or {\"cards\": [...]}")
    return [c for c in cards if isinstance(c, dict)]


def _handle_fleet(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.fleet import LeaseStore, fleet_status, partition_cards, run_fleet

    if args.action == "status":
        return {"command": "fleet.status", **fleet_status()}, EXIT_OK
    if args.action == "leases":
        active = LeaseStore().active()
        return {"command": "fleet.leases", "active": len(active), "leases": active}, EXIT_OK
    if args.action == "plan":
        plan = partition_cards(args.root, _fleet_cards(args.cards), agents=int(args.agents))
        return {"command": "fleet.plan", "dry_run": dry_run, **plan}, EXIT_OK
    if args.action == "run":
        test_command = args.test_command.split() if getattr(args, "test_command", "") else None
        post_command = args.post_merge_command.split() if getattr(args, "post_merge_command", "") else None
        result = run_fleet(args.root, _fleet_cards(args.cards), agents=int(args.agents),
                           test_command=test_command, post_merge_test_command=post_command, dry_run=dry_run)
        return {"command": "fleet.run", "dry_run": dry_run, **result}, EXIT_OK
    raise UsageError(f"unknown fleet action {args.action}")


def _handle_judgment(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.judgment import (
        corpus_stats,
        evaluate_local_router,
        export_corpus,
        harvest_judgments,
        local_route_skills,
        train_and_save,
    )

    if args.action == "stats":
        return {"command": "judgment.stats", **corpus_stats()}, EXIT_OK
    if args.action == "retention":
        from distr.core.judgment.retention import apply_retention, backup_corpus, retention_report

        if dry_run or not getattr(args, "apply", False):
            report = retention_report(days=int(args.days), max_records=int(args.max_records))
            backup = (backup_corpus(args.backup_to, dry_run=True)
                      if getattr(args, "backup_to", "") else None)
            return {"command": "judgment.retention", "dry_run": True, **report,
                    "backup": backup}, EXIT_OK
        report = apply_retention(days=int(args.days), max_records=int(args.max_records), dry_run=False)
        backup = (backup_corpus(args.backup_to) if getattr(args, "backup_to", "") else None)
        return {"command": "judgment.retention", "dry_run": False, **report,
                "backup": backup}, EXIT_OK
    if args.action == "harvest":
        if dry_run:
            return {"command": "judgment.harvest", "dry_run": True, "stats": corpus_stats()}, EXIT_OK
        result = harvest_judgments()
        return {"command": "judgment.harvest", **result}, EXIT_OK
    if args.action == "train":
        if dry_run:
            return {"command": "judgment.train", "dry_run": True, "would_train": "local_router_model",
                    "stats": corpus_stats()}, EXIT_OK
        return {"command": "judgment.train", **train_and_save()}, EXIT_OK
    if args.action == "eval":
        report = evaluate_local_router(record_feedback=(not dry_run))
        return {"command": "judgment.eval", "dry_run": dry_run, **report}, EXIT_OK if report["meets_target"] else EXIT_FINDINGS
    if args.action == "route":
        hits = local_route_skills(args.query, limit=max(1, int(args.limit)))
        return {"command": "judgment.route", "query": args.query, "hits": hits}, EXIT_OK
    if args.action == "export":
        if dry_run:
            from distr.core.judgment.corpus import load_corpus

            rows = load_corpus()
            eligible = len(rows) if args.include_local else sum(1 for r in rows if r.get("consent") == "export_allowed")
            return {"command": "judgment.export", "dry_run": True, "dest": args.dest,
                    "would_export": eligible}, EXIT_OK
        result = export_corpus(args.dest, include_local_only=bool(args.include_local))
        return {"command": "judgment.export", **result}, EXIT_OK
    raise UsageError(f"unknown judgment action {args.action}")


def _handle_factory(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.workflow.skill_factory import factory_metrics, run_factory

    if args.action == "status":
        return {"command": "factory.status", **factory_metrics()}, EXIT_OK
    if args.action == "run":
        result = run_factory(root=args.root, dry_run=dry_run)
        return {"command": "factory.run", "dry_run": dry_run, **result}, EXIT_OK
    raise UsageError(f"unknown factory action {args.action}")


def _handle_proof(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.trust.proof import proof_coverage, verify_proof_bundle

    if args.action == "verify":
        result = verify_proof_bundle(args.file, root=(args.root or None), execute=not bool(args.offline))
        return {"command": "proof.verify", **result}, EXIT_OK if result.get("ok") else EXIT_FINDINGS
    if args.action == "coverage":
        result = proof_coverage()
        return {"command": "proof.coverage", **result}, EXIT_OK
    raise UsageError(f"unknown proof action {args.action}")


def _handle_substrate(args, *, dry_run: bool) -> tuple[dict[str, Any], int]:
    from distr.core.substrate import install_substrate, substrate_status, verify_substrate

    root = args.root if hasattr(args, "root") else "."
    home = args.home if getattr(args, "home", "") else None
    if args.action == "status":
        return {"command": "substrate.status", **substrate_status(root, home=home)}, EXIT_OK
    if args.action == "verify":
        result = verify_substrate(root, home=home)
        return {"command": "substrate.verify", **result}, EXIT_OK if result["ok"] else EXIT_FINDINGS
    if args.action == "install":
        harnesses = [h.strip() for h in str(args.harnesses or "").split(",") if h.strip()]
        try:
            result = install_substrate(root, harnesses, home=home, profile=args.profile,
                                       force=bool(args.force), dry_run=dry_run)
        except (ValueError, RuntimeError) as exc:
            return {"command": "substrate.install", "error": "substrate_error", "message": str(exc)}, EXIT_FINDINGS
        return {"command": "substrate.install", "dry_run": dry_run, **result}, EXIT_OK
    raise UsageError(f"unknown substrate action {args.action}")


_HANDLERS: dict[str, Callable[..., tuple[dict[str, Any], int]]] = {
    "skills": _handle_skills,
    "mcp": _handle_mcp,
    "graph": _handle_graph,
    "drift": _handle_drift,
    "design": _handle_design,
    "revert": _handle_revert,
    "context": _handle_context,
    "policy": _handle_policy,
    "ecc": lambda args, dry_run: _handle_skills(
        argparse.Namespace(action="ecc-audit", limit=getattr(args, "limit", 20)), dry_run=dry_run),
    "ops": _handle_ops,
    "substrate": _handle_substrate,
    "proof": _handle_proof,
    "factory": _handle_factory,
    "judgment": _handle_judgment,
    "fleet": _handle_fleet,
    "profile": _handle_profile,
    "harness": _handle_harness,
    "panel": _handle_panel,
    "replay": _handle_replay,
    "dhb": _handle_dhb,
    "packs": _handle_packs,
    "setup": _handle_setup,
}


def run(argv: list[str] | None = None) -> tuple[dict[str, Any], int]:
    args_list = list(sys.argv[1:] if argv is None else argv)
    rest, as_json, dry_run = _extract_globals(args_list)
    try:
        parsed = _parser().parse_args(rest)
        handler = _HANDLERS[str(parsed.group)]
        payload, code = handler(parsed, dry_run=dry_run)
        if dry_run:
            payload.setdefault("dry_run", True)
        payload.setdefault("command", f"{parsed.group}.{getattr(parsed, 'action', '')}")
        return payload, code
    except UsageError as exc:
        return {"error": "usage", "message": str(exc)}, EXIT_USAGE
    except Exception as exc:  # noqa: BLE001 - deterministic error envelope
        return {"error": type(exc).__name__, "message": str(exc)}, EXIT_USAGE


def format_human(payload: dict[str, Any]) -> str:
    if payload.get("error"):
        return f"error: {payload.get('message')}"
    command = payload.get("command", "decisions")
    if command == "skills.list":
        return f"{command}: {payload['total']} skills (showing {payload['count']})"
    if command == "skills.find":
        lines = [f"{command}: {len(payload['hits'])} hit(s) for {payload['query']!r}"]
        lines += [f"  - {h['id']} ({h['tier']}) score={h['score']}" for h in payload["hits"]]
        return "\n".join(lines)
    if command == "skills.doctor":
        return (f"{command}: checked={payload.get('skills_checked')} errors={payload.get('errors')} "
                f"warnings={payload.get('warnings')}")
    if command == "mcp.list":
        return f"{command}: profile={payload['profile']} tools={payload['count']}"
    if command == "drift":
        return f"drift: {payload['count']} item(s) across {payload['documents_scanned']} document(s)"
    if command == "design.lint":
        s = payload.get("summary") or {}
        return f"design.lint: errors={s.get('errors')} warnings={s.get('warnings')} ok={payload.get('ok')}"
    if command == "design.gate":
        return f"design.gate: {'PASS' if payload.get('ok') else 'BLOCKED'} ({payload.get('errors')} errors)"
    if command == "revert.run":
        return (f"revert {payload.get('card_id') or payload.get('track_id')}: ok={payload.get('ok')} "
                f"strategy={payload.get('strategy')} commits={len(payload.get('commits') or [])}")
    if command == "context.check":
        return f"context.check: ok={payload.get('ok')} stale={payload.get('stale')} files={payload.get('files')}"
    if command == "policy.check":
        return f"policy.check: {payload.get('decision')} (tool={payload.get('tool')} mode={payload.get('mode')})"
    return json.dumps(payload, default=str)[:400]


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    _rest, as_json, _dry = _extract_globals(args_list)
    payload, code = run(args_list)
    if as_json:
        print(json.dumps(payload, default=str))
    else:
        print(format_human(payload))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
