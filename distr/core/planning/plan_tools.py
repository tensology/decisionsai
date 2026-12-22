"""Plan tools for workflow steps (Decisions MCP / dev_agent_tools), 2026-11-11.

Workflow CLI steps run inside the project folder; these tools resolve that folder to its
Decisions project and board Plan workspace and act only through the Plan services
(validated edits, revision checks, ownership rules). They never write repository files
directly; Plan's own managed projection rules still apply to ordinary plan sections, and
the Requirements Pack is DB-only.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from distr.core.planning.provenance import origin_of

CONTENT_LIMIT = 20000
WRITE_SOURCES = {"derived": "workflow_derived", "new": "workflow_new"}


def _ok(tool: str, summary: str, **extra: Any) -> dict[str, Any]:
    return {"ok": True, "tool": tool, "summary": summary, "artifacts": [], **extra}


def _fail(tool: str, summary: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "tool": tool, "summary": summary, "artifacts": [], **extra}


def resolve_workspace(project_folder: Optional[str]) -> int:
    """Project folder -> Plan workspace id (creating the board plan workspace when the board exists)."""
    from distr.core.db.kanban import KanbanBoard
    from distr.core.db.projects import Project
    from distr.core.db.workflow import PlanWorkspace
    from distr.core.planning import service

    if not project_folder:
        raise LookupError("No project folder for this step.")
    target = Path(project_folder).expanduser().resolve()
    with service.get_session() as db:
        best = None
        for project in db.query(Project).filter(Project.folder_location.isnot(None)).all():
            if getattr(project, "deleted_at", None) is not None:
                continue
            try:
                root = Path(project.folder_location).expanduser().resolve()
            except (OSError, RuntimeError):
                continue
            if target == root or root in target.parents:
                if best is None or len(str(root)) > len(str(best[1])):
                    best = (project, root)
        if best is None:
            raise LookupError("This folder is not linked to a Decisions project.")
        project = best[0]
        workspace = (db.query(PlanWorkspace).filter(PlanWorkspace.project_id == project.id, PlanWorkspace.status != "archived")
                     .order_by(PlanWorkspace.modified_at.desc(), PlanWorkspace.id.desc()).first())
        if workspace is not None:
            return int(workspace.id)
        board = db.query(KanbanBoard).filter(KanbanBoard.default_project_id == project.id).order_by(KanbanBoard.id).first()
        if board is None:
            raise LookupError("The project has no board yet, so it has no Plan. Link a board to the project first.")
        board_key, board_name, project_id = f"decisions:{board.id}", board.name or project.name, int(project.id)
    return int(service.ensure_workspace(board_key=board_key, board_provider="decisions", board_name=board_name,
                                        project_id=project_id)["id"])


def _revisions(detail: dict[str, Any]) -> dict[str, int]:
    return {str(item["id"]): int(item.get("revision_count") or 0) for item in detail.get("items") or []}


def plan_snapshot(*, project_folder: Optional[str] = None, **_: Any) -> dict[str, Any]:
    from distr.core.planning import service
    from distr.core.planning.requirements_pack import ledger_from_items

    try:
        workspace_id = resolve_workspace(project_folder)
    except LookupError as exc:
        return _fail("plan_snapshot", str(exc))
    detail = service.get_workspace(workspace_id) or {}
    items = [{"id": i["id"], "item_type": i["item_type"], "title": i["title"], "content_format": i["content_format"],
              "revision": i.get("revision_count"), "origin": i.get("origin") or origin_of(i.get("last_source")),
              "last_generated_at": i.get("last_generated_at"), "content": (i.get("content") or "")[:CONTENT_LIMIT],
              "content_truncated": len(i.get("content") or "") > CONTENT_LIMIT} for i in detail.get("items") or []]
    ledger = ledger_from_items(detail.get("items") or [])
    return _ok("plan_snapshot", f"Plan #{workspace_id} has {len(items)} sections; requirements {ledger['counts']}.",
               workspace_id=workspace_id, board=detail.get("board_name"), items=items, requirements=ledger)


def plan_scan_project(force: bool = False, *, project_folder: Optional[str] = None, **_: Any) -> dict[str, Any]:
    from distr.core.planning import service

    try:
        workspace_id = resolve_workspace(project_folder)
        service.ensure_plan_scaffold(workspace_id)
        result = service.materialize_project_scan(workspace_id, force=bool(force), instruction="Existing Project workflow scan")
    except (LookupError, ValueError) as exc:
        return _fail("plan_scan_project", str(exc))
    updated = result.get("updated") or []
    return _ok("plan_scan_project", f"Scanned the project; updated {', '.join(map(str, updated)) or 'nothing'}.",
               workspace_id=workspace_id, updated=updated, skipped=result.get("skipped") or [],
               validation_warnings=result.get("validation_warnings") or [], summary_detail=result.get("summary"))


def plan_write_artifacts(edits: list, origin: str = "new", *, project_folder: Optional[str] = None, **_: Any) -> dict[str, Any]:
    from distr.core.planning import service

    source = WRITE_SOURCES.get(str(origin or "new").strip().lower())
    if source is None:
        return _fail("plan_write_artifacts", "origin must be 'derived' or 'new'.")
    if not isinstance(edits, list) or not edits:
        return _fail("plan_write_artifacts", "Provide a non-empty list of edits.")
    try:
        workspace_id = resolve_workspace(project_folder)
        detail = service.get_workspace(workspace_id) or {}
        manual = {int(i["id"]) for i in detail.get("items") or [] if (i.get("origin") or origin_of(i.get("last_source"))) == "user"}
        blocked = [e.get("id") for e in edits if isinstance(e, dict) and e.get("id") in manual]
        if blocked:
            return _fail("plan_write_artifacts", "These sections were edited by the owner and are kept as overrides: "
                         + ", ".join(f"#{i}" for i in blocked) + ". Leave them or ask the owner.")
        clean = [dict(e) for e in edits]
        for edit in clean:
            if isinstance(edit, dict) and edit.get("id") is None and not edit.get("content_format"):
                edit["content_format"] = "markdown"
        results = service.apply_agent_edits(workspace_id, edits=clean, expected_revisions=_revisions(detail),
                                            instruction="Workflow step", source=source)
    except (LookupError, ValueError, PermissionError) as exc:
        return _fail("plan_write_artifacts", f"Not saved: {exc}")
    warnings = [f"{r.get('item_type')} #{r.get('id')}: {w}" for r in results for w in r.get("validation_warnings") or []]
    return _ok("plan_write_artifacts", f"Saved {len(results)} plan artifact(s).", workspace_id=workspace_id,
               saved=[{"id": r["id"], "item_type": r["item_type"], "revision": r.get("revision_count")} for r in results],
               validation_warnings=warnings)


def plan_derive_from_design(*, project_folder: Optional[str] = None, **_: Any) -> dict[str, Any]:
    from distr.core.planning.derive import derive_from_design

    try:
        workspace_id = resolve_workspace(project_folder)
        result = derive_from_design(workspace_id)
    except (LookupError, ValueError) as exc:
        return _fail("plan_derive_from_design", str(exc))
    return _ok("plan_derive_from_design", f"Derived {', '.join(result['updated']) or 'no changes'} from {result['screens']} screens.",
               workspace_id=workspace_id, **result)


def plan_requirements_pack(new_instructions: str = "", *, project_folder: Optional[str] = None, **_: Any) -> dict[str, Any]:
    from distr.core.planning.requirements_pack import generate_requirements_pack

    try:
        workspace_id = resolve_workspace(project_folder)
        result = generate_requirements_pack(workspace_id, new_instructions=str(new_instructions or ""))
    except (LookupError, ValueError) as exc:
        return _fail("plan_requirements_pack", str(exc))
    counts = result["ledger"]["counts"]
    return _ok("plan_requirements_pack",
               f"Requirements Pack saved in Decisions (derived {counts['derived']}, new {counts['new']}, conflicts {counts['conflicts']}); "
               f"not written to the repository.", workspace_id=workspace_id, item_id=result["item"].get("id"),
               ledger=result["ledger"], proposed_path=result["proposed_path"], written_to_repo=False)


def plan_build_tickets(tasks: list, *, project_folder: Optional[str] = None, **_: Any) -> dict[str, Any]:
    from distr.core.planning import service
    from distr.core.planning.build import PlanBuildConflict, build_tasks
    from distr.core.planning.requirements_pack import ledger_from_items

    try:
        workspace_id = resolve_workspace(project_folder)
        detail = service.get_workspace(workspace_id) or {}
        conflicts = set(ledger_from_items(detail.get("items") or [])["conflict_keys"])
        if conflicts and isinstance(tasks, list):
            blocked = []
            for task in tasks:
                if not isinstance(task, dict):
                    continue
                cited = _keys_in(" ".join(map(str, task.get("acceptance_criteria") or [])) + " " + str(task.get("description") or ""))
                if cited and cited <= conflicts:
                    blocked.append(str(task.get("key")))
            if blocked:
                return _fail("plan_build_tickets", "Resolve requirement conflicts first: "
                             + ", ".join(sorted(conflicts)) + f" (tasks {', '.join(blocked)}).")
        result = build_tasks(workspace_id, tasks=tasks, expected_revisions=_revisions(detail))
    except (LookupError, ValueError, PlanBuildConflict) as exc:
        return _fail("plan_build_tickets", f"No tickets built: {exc}")
    return _ok("plan_build_tickets", f"Built tickets: {result}", workspace_id=workspace_id, result=result)


def _keys_in(text: str) -> set[str]:
    import re
    return set(re.findall(r"\b(?:FR|NFR|INF|NEW)-\d{3,}\b", text))


_EDIT_SCHEMA = {"type": "object", "properties": {
    "id": {"type": "integer", "description": "Existing Plan item id to update (omit to create)"},
    "item_type": {"type": "string", "description": "brief, prd, frac, decision, document, wireframe, flows, architecture, erd, diagram"},
    "title": {"type": "string"}, "content": {"type": "string"},
    "content_format": {"type": "string", "description": "markdown, wire, or mermaid"}}, "required": ["content"]}

_REASON = {"type": "string", "description": "One line: why this step calls the tool (kept in the run log)"}

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "plan_snapshot": {"description": "Read this project's Decisions Plan: every section with its origin (derived/new/user), "
                      "content, revision, and the requirements ledger.",
                      "parameters": {"type": "object", "properties": {"reason": _REASON}, "required": ["reason"]}},
    "plan_scan_project": {"description": "Deterministically scan the linked repository (routes, pages, models, sitemap, files) and "
                          "refresh the Plan sections the scanner owns. Never overwrites the owner's edits.",
                          "parameters": {"type": "object", "properties": {"reason": _REASON, "force": {"type": "boolean", "default": False}}, "required": ["reason"]}},
    "plan_write_artifacts": {"description": "Create or update Plan sections through the validated Plan editor (wire DSL is validated "
                             "by the Plan renderer). origin='derived' for content reverse-engineered from the project, 'new' for "
                             "forward-looking design. Sections the owner edited are refused.",
                             "parameters": {"type": "object", "properties": {"edits": {"type": "array", "items": _EDIT_SCHEMA},
                                            "origin": {"type": "string", "enum": ["derived", "new"]}}, "required": ["edits"]}},
    "plan_derive_from_design": {"description": "Generate PRD, FRAC (stable FR keys) and ERD from the Plan's designed screens.",
                                "parameters": {"type": "object", "properties": {"reason": _REASON}, "required": ["reason"]}},
    "plan_requirements_pack": {"description": "Regenerate the Requirements Pack (derived history vs new instructions, conflicts) "
                               "in Decisions. Never writes to the repository.",
                               "parameters": {"type": "object", "properties": {"new_instructions": {"type": "string",
                                              "description": "Optional '- NEW-001: …' lines to add as forward-looking requirements"}, "reason": _REASON}, "required": ["reason"]}},
    "plan_build_tickets": {"description": "Create Backlog tickets from a dependency-ordered task graph (key, title, description, "
                           "parent_key, depends_on, source_item_ids, acceptance_criteria citing FR keys, skills, complexity, role).",
                           "parameters": {"type": "object", "properties": {"tasks": {"type": "array", "items": {"type": "object"}}},
                                          "required": ["tasks"]}},
    "plan_blueprint": {"description": "Return a machine-readable plan of this project: every page with its route, access, "
                       "stencil fields and sections, screenshot, links, the real ERD, and project assets (images, CSV, and so on). "
                       "Use this to build a ticket or a page from the plan.",
                       "parameters": {"type": "object", "properties": {"reason": _REASON}, "required": ["reason"]}},
    "plan_page_ticket": {"description": "Draft an actionable Backlog ticket for one page from its stencil (fields, sections, "
                         "access, links, screenshot). Does not create the ticket; pass the draft to plan_build_tickets to create it.",
                         "parameters": {"type": "object", "properties": {"route": {"type": "string"}, "reason": _REASON},
                                        "required": ["route", "reason"]}},
    "cutroom_cinetic": {
        "description": "Read Cinetic Studio cadence, audio peaks and tracked motion for a registered Blender preview and optional baseline. No edits or uploads.",
        "parameters": {"type": "object", "properties": {
            "item_id": {"type": "integer"}, "previz_version": {"type": "string"},
            "compare_version": {"type": "string"}, "reason": _REASON},
            "required": ["item_id", "reason"]}},
    "cutroom_director": {
        "description": "Local pre-vis evidence for visual pacing, comedy setup and payoff, rhythm, frame motion, accent offsets, and master audio sync. Review only. Defaults to latest board render. Use labeled zero-based cue frames.",
        "parameters": {"type":"object", "properties":{
            "item_id":{"type":"integer"}, "reason":_REASON,
            "previz_version":{"type":"string"}, "audio":{"type":"string"},
            "playhead_s":{"type":"number","minimum":0},
            "cues":{"type":"array","maxItems":48,"items":{"type":"object","properties":{
                "frame":{"type":"integer","minimum":0},"label":{"type":"string"}},"required":["frame","label"]}}},
            "required":["item_id","reason"]}},
    "cutroom_flow": {
        "description": "Read-only flow review. Measure visual breaks, per-beat pacing, lighting, floor reflections and action against sync. Select video or previz_version. See project .planning/flow-judge/board-ID.json for shot rules.",
        "parameters": {"type": "object", "properties": {
            "item_id": {"type": "integer"}, "audio": {"type": "string"},
            "video": {"type": "string"}, "previz_version": {"type": "string"},
            "fps": {"type": "number"}, "reason": _REASON,
            "compact": {"type": "boolean", "description": "Return findings and beat scores without long frame traces."}},
            "required": ["item_id", "audio", "fps", "reason"]}},
    "cutroom_sync": {
        "description": "Read soundtrack peaks at storyboard cues, compare storyboard reference windows, check render audio lag and preview picture retiming. Media paths are relative to project media. Anchors pair output and source frame boundaries. Does not edit media.",
        "parameters": {"type": "object", "properties": {
            "item_id": {"type": "integer"}, "audio": {"type": "string"},
            "video": {"type": "string"}, "previz_version": {"type": "string"},
            "fps": {"type": "number"},
            "envelope_start_frame": {"type": "integer", "minimum": 0,
                                     "description": "Return up to 480 per-frame audio levels starting here for animation."},
            "references": {"type": "array", "items": {"type": "string"},
                           "description": "Optional ordered board image keys, identity first, full body second, then action cues. Returns hashes and dimensions without uploading."},
            "anchors": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
            "reason": _REASON}, "required": ["item_id", "audio", "fps", "reason"]}},
    "cutroom_inspect": {"description": "Inspect a Cutroom storyboard timeline (all shots, layers, markers, total duration, and missing media).",
                        "parameters": {"type": "object", "properties": {"item_id": {"type": "integer"}, "reason": _REASON},
                                       "required": ["item_id", "reason"]}},
    "cutroom_edit_ops": {"description": "Preview (dry_run=true) or apply a multi-step Cutroom edit sequence (split_shot, trim_shot, reorder_shots, add_marker, add_layer, update_layer, remove_layer, ripple_voice_slot) atomically to a storyboard.",
                         "parameters": {"type": "object", "properties": {
                             "item_id": {"type": "integer"},
                             "ops": {"type": "array", "items": {"type": "object"}},
                             "dry_run": {"type": "boolean", "default": True},
                             "reason": _REASON,
                         }, "required": ["item_id", "ops", "reason"]}},
}


def plan_blueprint(*, project_folder: Optional[str] = None, **_: Any) -> dict[str, Any]:
    """Return the machine-readable plan: pages with stencils, links, ERD and assets."""
    from distr.core.planning.blueprint import plan_blueprint as build
    try:
        workspace_id = resolve_workspace(project_folder)
        data = build(workspace_id)
    except LookupError as exc:
        return _fail("plan_blueprint", str(exc))
    cov = data.get("coverage") or {}
    return _ok("plan_blueprint",
               f"Plan #{workspace_id}: {cov.get('page_count', 0)} pages, {cov.get('table_count', 0)} tables, "
               f"{cov.get('asset_count', 0)} assets, coverage {cov.get('state')}.",
               **data)


def plan_page_ticket(route: str, *, project_folder: Optional[str] = None, **_: Any) -> dict[str, Any]:
    """Draft an actionable ticket for one page from its stencil. Does not create the ticket."""
    from distr.core.planning.blueprint import page_ticket_draft
    if not str(route or "").strip():
        return _fail("plan_page_ticket", "Provide a page route such as /shop/checkout.")
    try:
        workspace_id = resolve_workspace(project_folder)
        data = page_ticket_draft(workspace_id, route)
    except LookupError as exc:
        return _fail("plan_page_ticket", str(exc))
    return _ok("plan_page_ticket", f"Draft ticket for {data['route']}: {data['title']}.", **data)


def _cutroom_storyboard(workspace_id: int, item_id: int) -> dict[str, Any]:
    from distr.core.planning import service

    workspace = service.get_workspace(workspace_id) or {}
    for item in workspace.get("items", []):
        if (item.get("id") == item_id and item.get("item_type") == "wireframe"
                and item.get("content_format") == "wire"
                and "# decisions-board: generative" not in (item.get("content") or "")):
            return item
    raise LookupError(f"Storyboard item {item_id} not found in workspace #{workspace_id}.")


def cutroom_inspect(item_id: int, *, project_folder: Optional[str] = None, **_: Any) -> dict[str, Any]:
    """Inspect a Cutroom storyboard timeline with full untruncated shots, layers, and markers."""
    from pathlib import Path
    from distr.core.planning.cutroom_ops import inspect_timeline

    try:
        workspace_id = resolve_workspace(project_folder)
        item = _cutroom_storyboard(workspace_id, int(item_id))
        pdir = Path(project_folder) if project_folder else None
        info = inspect_timeline(str(item.get("content") or ""), project_folder=pdir)
    except Exception as exc:
        return _fail("cutroom_inspect", str(exc))
    return _ok(
        "cutroom_inspect",
        f"Storyboard #{item_id}: {info['shot_count']} shots, {info['layer_count']} layers, {info['marker_count']} markers ({info['total_duration_s']}s).",
        item_id=int(item_id),
        revision=item.get("revision_count"),
        **info,
    )


def cutroom_sync(item_id: int, audio: str, fps: float, *, video=None, previz_version=None,
                 anchors=None, references=None, envelope_start_frame=None, project_folder=None, **_) -> dict[str, Any]:
    from distr.core.planning.blender_previz import get_previz_media
    from distr.core.planning.cutroom_sync import analyze, motion_envelope, reference_bundle, reference_windows
    from distr.core.planning.timeline_export import _safe_media_path

    try:
        board = cutroom_inspect(item_id, project_folder=project_folder)
        if not board["ok"]:
            raise ValueError(board["summary"])
        root = Path(project_folder).resolve()
        if video and previz_version:
            raise ValueError("Choose a media file or a pre-vis version.")
        master = _safe_media_path(root, audio)
        render = _safe_media_path(root, video) if video else None
        if previz_version:
            render = get_previz_media(root / ".planning", int(item_id), previz_version, "video")[0]
        if not master or (video and not render) or any(
            path and not path.resolve().is_relative_to(root) for path in (render, master)
        ):
            raise ValueError("Media must exist inside this project.")
        data = analyze(master, board["markers"], float(fps), render, anchors)
        if envelope_start_frame is not None:
            if type(envelope_start_frame) is not int or envelope_start_frame < 0:
                raise ValueError("Use a nonnegative audio envelope frame.")
            levels = motion_envelope(master, float(fps))
            data["envelope"] = dict(start_frame=envelope_start_frame, total_frames=len(levels),
                                    values=levels[envelope_start_frame:envelope_start_frame + 480])
        if references:
            data["references"] = reference_bundle(root / ".planning", board["shots"], references)
        if render:
            data["picture"] = reference_windows(render, root / ".planning", board["shots"])
        return _ok("cutroom_sync", f"Measured {len(data['cues'])} storyboard cues.",
                   revision=board["revision"], **data)
    except Exception as exc:
        return _fail("cutroom_sync", str(exc))


def cutroom_cinetic(item_id, *, previz_version=None, compare_version=None, project_folder=None, **_):
    from .cutroom_cinetic import check
    try:
        root = Path(project_folder).resolve()
        planning = (root / ".planning").resolve()
        if not planning.is_relative_to(root):
            raise ValueError("Planning folder escapes project.")
        board = cutroom_inspect(item_id, project_folder=project_folder)
        if not board["ok"]:
            raise ValueError(board["summary"])
        report = check(planning, board["item_id"], previz_version, compare_version)
        return _ok("cutroom_cinetic", "Cinetic Studio measurements, review only.",
                   review_only=True, revision=board["revision"], **report)
    except Exception as exc:
        return _fail("cutroom_cinetic", str(exc))


def cutroom_director(item_id, *, previz_version=None, audio=None, playhead_s=0,
                     cues=None, project_folder=None, **_):
    from .cutroom_director import board_report
    from .timeline_export import _safe_media_path
    try:
        root = Path(project_folder).resolve()
        planning = (root / ".planning").resolve()
        if not planning.is_relative_to(root):
            raise ValueError("Planning folder escapes project.")
        master = _safe_media_path(root, audio) if audio else None
        if audio and (Path(audio).is_absolute() or not master or not master.is_relative_to(root)):
            raise ValueError("Select project audio.")
        board = cutroom_inspect(item_id, project_folder=project_folder)
        if not board["ok"]:
            raise ValueError(board["summary"])
        data = board_report(planning, board, previz_version, master, float(playhead_s), cues)
        return _ok("cutroom_director", f"Reviewed {data['version']} at frame {data['playhead_frame']}.",
                   review_only=True, **data)
    except Exception as exc:
        return _fail("cutroom_director", str(exc))


def cutroom_flow(item_id: int, audio: str, fps: float, *, video=None, previz_version=None,
                 project_folder=None, compact=False, **_) -> dict[str, Any]:
    import json
    from distr.core.planning.blender_previz import get_previz_media
    from distr.core.planning.cutroom_flow import judge
    from distr.core.planning.timeline_export import _safe_media_path

    try:
        root = Path(project_folder).resolve()
        planning = root / ".planning"
        if not planning.resolve().is_relative_to(root):
            raise ValueError("Planning folder escapes project.")
        if bool(video) == bool(previz_version):
            raise ValueError("Choose one video or pre-vis version.")
        for path in (audio, video):
            if path and (Path(path).is_absolute() or ".." in Path(path).parts):
                raise ValueError("Expected a project media path.")
        result = cutroom_sync(item_id, audio, fps, video=video, previz_version=previz_version,
                              project_folder=project_folder)
        if not result["ok"]:
            raise ValueError(result["summary"])
        board = cutroom_inspect(item_id, project_folder=project_folder)
        if not board["ok"] or board["revision"] != result["revision"]:
            raise ValueError("Storyboard changed during analysis.")
        render = (get_previz_media(planning, int(item_id), previz_version, "video")[0]
                  if previz_version else _safe_media_path(root, video))
        rules_file = planning / "flow-judge" / f"board-{int(item_id)}.json"
        if not rules_file.resolve().is_relative_to(root):
            raise ValueError("Review rules escape project.")
        rules = json.loads(rules_file.read_text()) if rules_file.exists() else {}
        data = judge(render, _safe_media_path(root, audio), planning, board["shots"], result, rules)
        if compact:
            data.pop("frame_series")
            data["sync"] = {key: result[key] for key in ("summary", "fps", "duration_s", "audio_check")}
            for beat in data["beats"]:
                evidence = beat.pop("evidence")
                beat["audio"] = evidence["audio"]
                if "action" in evidence:
                    beat["action"] = {k: v for k, v in evidence["action"].items()
                                      if k not in ("profile", "foot_band_dark_coverage", "weak_connection_frames")}
        return _ok("cutroom_flow", f"Flow {data['flow_score']}, {len(data['breaks'])} findings.",
                   item_id=item_id, revision=result["revision"], source=video or previz_version, **data)
    except Exception as exc:
        return _fail("cutroom_flow", str(exc))


def cutroom_edit_ops(
    item_id: int,
    ops: list[dict[str, Any]],
    *,
    dry_run: bool = True,
    reason: str = "",
    project_folder: Optional[str] = None,
    **_: Any,
) -> dict[str, Any]:
    """Dry-run diff or apply a multi-step Cutroom edit sequence atomically."""
    from pathlib import Path
    from distr.core.planning import service
    from distr.core.planning.cutroom_ops import plan_cutroom_diff

    try:
        workspace_id = resolve_workspace(project_folder)
        item = _cutroom_storyboard(workspace_id, int(item_id))
        pdir = Path(project_folder) if project_folder else None
        diff = plan_cutroom_diff(str(item.get("content") or ""), list(ops or []), project_dir=pdir)
        if dry_run:
            return _ok(
                "cutroom_edit_ops",
                f"Dry-run diff ({diff['op_count']} ops): shots {diff['before_shots']}->{diff['after_shots']}, "
                f"layers {diff['before_layers']}->{diff['after_layers']}, duration {diff['before_duration_s']}s->{diff['after_duration_s']}s.",
                dry_run=True,
                **{k: v for k, v in diff.items() if k != "next_content"},
            )
        updated = service.update_item(
            int(item_id),
            content=diff["next_content"],
            source="ai",
            instruction=str(reason or f"Applied {diff['op_count']} Cutroom ops"),
            expected_revision=item.get("revision_count"),
            workspace_id=workspace_id,
        )
        return _ok(
            "cutroom_edit_ops",
            f"Applied {diff['op_count']} Cutroom ops to storyboard #{item_id} (rev {updated.get('revision_count')}).",
            dry_run=False,
            item_id=int(item_id),
            revision=updated.get("revision_count"),
            **{k: v for k, v in diff.items() if k != "next_content"},
        )
    except Exception as exc:
        return _fail("cutroom_edit_ops", str(exc))


DISPATCH = {
    "plan_snapshot": plan_snapshot,
    "plan_scan_project": plan_scan_project,
    "plan_write_artifacts": plan_write_artifacts,
    "plan_derive_from_design": plan_derive_from_design,
    "plan_requirements_pack": plan_requirements_pack,
    "plan_build_tickets": plan_build_tickets,
    "plan_blueprint": plan_blueprint,
    "plan_page_ticket": plan_page_ticket,
    "cutroom_sync": cutroom_sync,
    "cutroom_cinetic": cutroom_cinetic,
    "cutroom_director": cutroom_director,
    "cutroom_flow": cutroom_flow,
    "cutroom_inspect": cutroom_inspect,
    "cutroom_edit_ops": cutroom_edit_ops,
}
