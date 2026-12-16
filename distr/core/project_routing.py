"""Local project inference shared by ticket entry points."""
from difflib import SequenceMatcher
import json
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

_KEYWORD_STOPWORDS = frozenset({
    "the", "my", "a", "an", "and", "project", "app", "for", "to",
    "that", "this", "these", "those", "it", "its", "is", "are", "was", "were",
    "be", "been", "in", "on", "of", "at", "by", "from", "with", "about", "as",
    "or", "but", "if", "so", "do", "did", "can", "could", "would", "should",
    "have", "has", "had", "not", "no", "yes", "you", "your", "me", "i", "we",
    "they", "he", "she", "there", "here", "what", "when", "where", "why",
    "how", "just", "like", "all", "some", "any", "more", "get", "got", "go",
    "going", "really", "actually", "well", "yeah", "show", "work", "thing",
    "stuff", "now", "new", "old", "demo", "video", "intro", "plan", "web",
    "mobile", "site", "pop",
})

_MAIL_SERVICE_PROJECT_NAMES = frozenset({"mailshot"})
_GENERIC_SINGLE_PROJECT_TERMS = frozenset({"decisions", "trading", "mailshot", "mail shot"})
_NON_PROJECT_INTENT_RE = re.compile(
    r"\b(?:"
    r"not\s+for\s+(?:(?:a|any|the)\s+)?projects?"
    r"|not\s+(?:a|an)\s+project"
    r"|outside\s+(?:of\s+)?(?:(?:a|any|the)\s+)?projects?"
    r"|no\s+project(?:\s+(?:needed|required|involved))?"
    r"|open[\s-]+ended"
    r"|deactivate\s+(?:the\s+|this\s+|current\s+)?project"
    r"|turn\s+off\s+(?:the\s+|this\s+)?project"
    r"|stop\s+working\s+on\s+(?:the\s+|this\s+)?project"
    r")\b",
    re.I,
)
_MENTION_NUMBER_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
}
_PROJECT_DEV_INTENT_RE = re.compile(
    r"\b(?:project|repo|repository|codebase|ticket|kanban|board|deploy|deployment|"
    r"branch|commit|pull request|pr|bug|refactor|code|build|tests?)\b",
    re.I,
)
_MAIL_LOOKUP_INTENT_RE = re.compile(
    r"\b(?:gmail|email|emails|mail|inbox|thread|messages?|drafts?|spam|reply|send|"
    r"check my|search my|find .*mail)\b",
    re.I,
)


def _mention_words(text: str) -> list[str]:
    return [
        _MENTION_NUMBER_WORDS.get(word, word)
        for word in re.findall(r"[a-z0-9]+", str(text or "").lower())
    ]


def _project_aliases(project, *, include_bare_decisions: bool = False) -> list[str]:
    try:
        extra = json.loads(getattr(project, "additional_trigger_words", None) or "[]")
    except (ValueError, TypeError):
        extra = []
    if not isinstance(extra, list):
        extra = []
    aliases: list[str] = []
    for candidate in [getattr(project, "name", None) or "", *(x for x in extra if isinstance(x, str))]:
        clean = str(candidate or "").strip()
        if clean and clean not in aliases:
            aliases.append(clean)
    if include_bare_decisions and (getattr(project, "name", "") or "").lower() == "decisionsai" and "Decisions" not in aliases:
        aliases.append("Decisions")
    return aliases


def score_project_mention(text: str, project, *, min_confidence: float = 0.90) -> tuple[float, str, int, str]:
    """Return (confidence, matched_term, token_count, joined_alias) for an explicit project mention."""
    raw_text = str(text or "").strip()
    if not raw_text or len(raw_text) < 3 or _NON_PROJECT_INTENT_RE.search(raw_text):
        return (0.0, "", 0, "")
    text_words = _mention_words(raw_text)
    if not text_words:
        return (0.0, "", 0, "")
    max_n = min(len(text_words), 5)
    grams_by_len: dict[int, list[str]] = {
        n: ["".join(text_words[i:i + n]) for i in range(len(text_words) - n + 1)]
        for n in range(1, max_n + 1)
    }
    all_grams = {gram for grams in grams_by_len.values() for gram in grams}

    best: tuple[float, int, int, str, str] = (0.0, 0, 0, "", "")
    for alias in _project_aliases(project, include_bare_decisions=False):
        alias_words = _mention_words(alias)
        if not alias_words:
            continue
        alias_joined = "".join(alias_words)
        alias_norm = re.sub(r"\s+", " ", alias.strip().lower())
        is_generic = alias_joined in _GENERIC_SINGLE_PROJECT_TERMS or alias_norm in _GENERIC_SINGLE_PROJECT_TERMS

        if is_generic:
            if (
                alias_joined in _MAIL_SERVICE_PROJECT_NAMES
                and _MAIL_LOOKUP_INTENT_RE.search(raw_text)
                and not _PROJECT_DEV_INTENT_RE.search(raw_text)
            ):
                continue
            explicit_framing = bool(
                _PROJECT_DEV_INTENT_RE.search(raw_text)
                or re.search(
                    r"\b(?:activate|switch\s+to|use|open|in|for|on|under)\s+"
                    r"(?:the\s+)?(?:project\s+)?" + re.escape(alias.strip()) + r"(?!\w)",
                    raw_text,
                    re.I,
                )
            )
            if not explicit_framing:
                continue

        exact_boundary = bool(re.search(r"(?<!\w)" + re.escape(alias.strip()) + r"(?!\w)", raw_text, re.I))
        exact_gram = alias_joined in all_grams
        score = 0.0
        if exact_boundary or exact_gram:
            score = 1.0
        elif not is_generic and len(alias_joined) >= 5:
            # Allow close typos (e.g. "Storefront" -> "Storefront") only when similarity >= min_confidence.
            candidate_lens = {n for n in (1, len(alias_words), max(1, len(alias_words) - 1), len(alias_words) + 1) if 1 <= n <= max_n}
            for n in candidate_lens:
                for gram in grams_by_len.get(n, ()):
                    if len(gram) < 5:
                        continue
                    if gram in _GENERIC_SINGLE_PROJECT_TERMS and not _PROJECT_DEV_INTENT_RE.search(raw_text):
                        continue
                    ratio = SequenceMatcher(None, gram, alias_joined).ratio()
                    if ratio >= min_confidence and ratio > score:
                        score = ratio

        if score >= min_confidence:
            cand = (round(score, 4), len(alias_words), len(alias_joined), alias, alias_joined)
            if cand[:3] > best[:3]:
                best = cand

    return (best[0], best[3], best[1], best[4])


def detect_high_confidence_project_mention(
    db,
    text: str,
    *,
    min_confidence: float = 0.90,
) -> dict | None:
    """Return the unique project matched with confidence >= min_confidence, or None."""
    raw = str(text or "").strip()
    if not raw or len(raw) < 3:
        return None
    if raw.startswith(("[DECISIONS DEVELOPMENT THREAD]", "This is a DecisionsAI automation run.", "Run the linked workflow.")):
        return None
    if _NON_PROJECT_INTENT_RE.search(raw):
        return None

    from distr.core.db.projects import Project

    projects = db.query(Project).filter(Project.deleted_at.is_(None)).all()
    scored = []
    for project in projects:
        conf, term, tok_count, joined = score_project_mention(raw, project, min_confidence=min_confidence)
        if conf >= min_confidence:
            scored.append((conf, tok_count, len(joined), joined, project, term))

    if not scored:
        return None
    scored.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
    top = scored[0]
    if len(scored) > 1:
        second = scored[1]
        if top[0] == second[0] and top[3] != second[3]:
            # Prefer a more specific superstring name (e.g. "DecisionsAI Tutorials" over "DecisionsAI"),
            # but reject truly ambiguous ties (e.g. "Storefront" and "Trading").
            if second[3] not in top[3]:
                return None
    project = top[4]
    return {
        "project_id": int(project.id),
        "project_name": str(project.name),
        "confidence": float(top[0]),
        "matched_term": top[5],
    }


def detect_project_activation_candidate(
    user_text: str,
    *,
    chat_id: int | None = None,
    min_confidence: float = 0.90,
) -> dict | None:
    """Detect a >=90% project mention that could be offered for activation without mutating DB state."""
    text = str(user_text or "").strip()
    if not text or len(text) < 3 or _NON_PROJECT_INTENT_RE.search(text):
        return None
    if text.startswith(("[DECISIONS DEVELOPMENT THREAD]", "This is a DecisionsAI automation run.", "Run the linked workflow.")):
        return None
    try:
        from distr.core.db import get_session
        from distr.core.kanban.scope import active_project
        from distr.core.workflow.development_threads import is_development_thread

        with get_session() as db:
            if chat_id and is_development_thread(db, int(chat_id)):
                return None
            match = detect_high_confidence_project_mention(db, text, min_confidence=min_confidence)
            if not match:
                return None
            current = active_project(db)
            if current is not None and int(current.id) == int(match["project_id"]):
                return None
            return match
    except Exception:
        logger.debug("Project activation candidate detection skipped", exc_info=True)
    return None


def _keyword_tokens(text: str) -> set[str]:
    return {
        word
        for word in re.findall(r"[a-z0-9]+", str(text or "").lower())
        if len(word) > 1 and word not in _KEYWORD_STOPWORDS
    }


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
        words = _keyword_tokens(request)
        scored = [(max((len(words.intersection(_keyword_tokens(a))) for a in aliases(p)), default=0), p) for p in projects]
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
    if not text or len(text) < 3 or _NON_PROJECT_INTENT_RE.search(text):
        return None
    # Skip internal harness/automation prompts so background runs never hijack active project.
    if text.startswith(("[DECISIONS DEVELOPMENT THREAD]", "This is a DecisionsAI automation run.", "Run the linked workflow.")):
        return None
    try:
        from distr.core.db import get_session
        from distr.core.db.projects import Project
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
            matched = db.get(Project, int(project_id))
            norm_name = re.sub(r"[^a-z0-9]+", "", str(getattr(matched, "name", "") or "").lower())
            if (
                norm_name in _MAIL_SERVICE_PROJECT_NAMES
                and _MAIL_LOOKUP_INTENT_RE.search(text)
                and not _PROJECT_DEV_INTENT_RE.search(text)
            ):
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
