"""Local project inference shared by ticket entry points."""
import json
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)


def infer_ticket_project(db, request, *, explicit=None, repo_path=None, source_chat_id=None, current_project_id=None):
    from distr.core.db import Chat
    from distr.core.db.projects import Project

    projects = db.query(Project).filter(Project.deleted_at.is_(None)).all()
    scoped_project = next((p for p in projects if p.id == current_project_id), None)
    current = scoped_project or next((p for p in projects if p.in_use), None)
    def aliases(project):
        try:
            extra = json.loads(project.additional_trigger_words or "[]")
        except (ValueError, TypeError):
            extra = []
        if not isinstance(extra, list):
            extra = []
        return [project.name or "", *(x for x in extra if isinstance(x, str)),
                *( ["Decisions"] if (project.name or "").lower() == "decisionsai" else [])]
    def named(value):
        from distr.core.work_intake.service import _named_projects

        spoken = _named_projects(str(value or ""), projects)
        return spoken or [p for p in projects if str(p.id) == str(value) or any(
            a and re.search(r"(?<!\w)" + re.escape(a) + r"(?!\w)", str(value or ""), re.I)
            for a in aliases(p))]
    chosen, reason, low = None, "current", False
    directed = [p for p in projects if any(a and re.search(
        r"\b(?:in|for|on|under)\s+(?:the\s+)?(?:project\s+)?" + re.escape(a) + r"(?!\w)", str(request or ""), re.I)
        for a in aliases(p))]
    explicit_matches = named(explicit) if explicit else directed or named(request)
    if len(explicit_matches) == 1:
        chosen, reason = explicit_matches[0], "explicit"
    elif explicit_matches or explicit:
        low = True
    if chosen is None and not low:
        paths = [repo_path] if repo_path else re.findall(r"(?:/|~/)[^\s,;]+", str(request or ""))
        matches = [p for p in projects if p.folder_location and any(
            Path(path).expanduser() == Path(p.folder_location).expanduser()
            or Path(p.folder_location).expanduser() in Path(path).expanduser().parents for path in paths if path)]
        if len(matches) == 1:
            chosen, reason = matches[0], "repo"
        elif len(matches) > 1:
            low = True
    if chosen is None and not low and source_chat_id:
        chat = db.get(Chat, int(source_chat_id))
        chosen = next((p for p in projects if chat and p.id == chat.project_id), None)
        if chosen:
            reason = "source_thread"
    if chosen is None and not low and scoped_project is None:
        words = set(re.findall(r"[a-z0-9]+", str(request or "").lower())) - {"the", "my", "a", "an", "and", "project", "app", "for", "to"}
        scored = [(max((len(words.intersection(re.findall(r"[a-z0-9]+", a.lower()))) for a in aliases(p)), default=0), p) for p in projects]
        scored = sorted((row for row in scored if row[0]), key=lambda row: row[0], reverse=True)
        if scored and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            chosen, reason = scored[0][1], "keywords"
    if chosen is None:
        chosen, low = current, True
    mismatch = bool(chosen and current and chosen.id != current.id)
    flag = mismatch or low
    result = {"project_id": chosen.id if chosen else None, "reason": reason,
              "mismatch": mismatch, "low_confidence": low, "flagged": flag,
              "warning": "Project routing needs review: " + ("inferred project differs from current project." if mismatch else "low confidence; using current project.") if flag else ""}
    if flag:
        logger.warning("Ticket project routing: current=%s selected=%s reason=%s low_confidence=%s", current.id if current else None, result["project_id"], reason, low)
    return result


def auto_activate_project_from_message(
    user_text: str,
    *,
    chat_id: int | None = None,
) -> dict | None:
    """Silently activate a uniquely, explicitly named project during conversation.

    Only switches when the message unambiguously names one project (explicit match,
    never low-confidence keyword guesses) so background context, the linked Kanban
    board, terminals, and tickets stay aligned with what the user is talking about.
    """
    text = str(user_text or "").strip()
    if not text or len(text) < 3:
        return None
    # Skip internal harness/automation prompts so background runs never hijack active project.
    if text.startswith(("[DECISIONS DEVELOPMENT THREAD]", "This is a DecisionsAI automation run.", "Run the linked workflow.")):
        return None
    try:
        from distr.core.db import get_session
        from distr.core.workflow.development_threads import is_development_thread

        with get_session() as db:
            if chat_id and is_development_thread(db, int(chat_id)):
                return None
            inferred = infer_ticket_project(db, text, source_chat_id=chat_id)
            if inferred.get("reason") != "explicit" or inferred.get("low_confidence"):
                return None
            project_id = inferred.get("project_id")
            if not project_id:
                return None
            from distr.core.kanban.scope import active_project

            current = active_project(db)
            if current is not None and int(current.id) == int(project_id):
                return {"project_id": int(project_id), "switched": False}
        from distr.core.agent.services.rag.project import activate_project

        result = activate_project(int(project_id))
        if isinstance(result, dict) and result.get("success"):
            logger.info(
                "Auto-activated project %s (%s) from conversation message",
                project_id,
                result.get("project_name") or "",
            )
            return {
                "project_id": int(project_id),
                "project_name": result.get("project_name") or "",
                "switched": True,
            }
    except Exception:
        logger.debug("Background project auto-activation skipped", exc_info=True)
    return None
