"""FreeFall-inspired 2-stage semantic target resolver for Basejump Live.

Instead of asking a voice-first Live model to guess raw pixel coordinates across
a multi-monitor desktop, the model names what it wants ("Pro Silva Cowbell tab",
"Inbox button", "second result", "search field") and this module resolves it:

1. Stage 1 (instant, <30 ms, zero tokens): scan the macOS Accessibility (AX)
   tree of visible windows on the opted-in displays, scoring by normalized
   words, role hints ("tab", "button", "field", "link", "menu"), and ordinals
   ("first", "second", "third", "last").
2. Stage 2 (vision fallback): if AX finds no confident match (custom web UI,
   unlabeled icons, canvas), send the latest sharp screenshot to Decisions'
   configured Vision LLM (e.g. DeepSeek V4.1 Flash on OpenRouter) and parse
   a 0..1000 grid coordinate back into global desktop points.

Also provides ``parse_act_line()`` for FreeFall-style batched ``act(lines)``
commands and ``check_screen_question()`` for fast visual verification.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import contextvars
import json
import logging
import math
import os
import re
import shlex
import sys
import time
from typing import Any, Callable, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

TEXT_ROLES = frozenset({"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"})
BUTTON_ROLES = frozenset({
    "AXButton", "AXMenuButton", "AXPopUpButton", "AXLink",
    "AXCheckBox", "AXRadioButton", "AXTab", "AXMenuItem", "AXMenuBarItem",
})
INTERACTIVE_ROLES = (
    TEXT_ROLES
    | BUTTON_ROLES
    | frozenset({"AXCell", "AXRow", "AXDisclosureTriangle", "AXImage", "AXStaticText", "AXHeading", "AXListItem"})
)
ROLE_HINTS: dict[str, frozenset[str]] = {
    "field": TEXT_ROLES,
    "box": TEXT_ROLES,
    "input": TEXT_ROLES,
    "textbox": TEXT_ROLES,
    "searchbox": TEXT_ROLES,
    "search": TEXT_ROLES,
    "bar": TEXT_ROLES,
    "button": BUTTON_ROLES,
    "btn": BUTTON_ROLES,
    "link": frozenset({"AXLink"}),
    "checkbox": frozenset({"AXCheckBox"}),
    "tab": frozenset({"AXTab", "AXRadioButton"}),
    "menu": frozenset({"AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXMenuBarItem"}),
    "row": frozenset({"AXRow", "AXCell", "AXListItem"}),
    "email": frozenset({"AXRow", "AXCell", "AXListItem", "AXStaticText", "AXLink", "AXButton"}),
    "message": frozenset({"AXRow", "AXCell", "AXListItem", "AXStaticText", "AXLink", "AXButton"}),
    "icon": frozenset({"AXButton", "AXImage", "AXTab", "AXRadioButton"}),
}
ORDINALS: dict[str, int] = {
    "first": 1, "1st": 1,
    "second": 2, "2nd": 2,
    "third": 3, "3rd": 3,
    "fourth": 4, "4th": 4,
    "fifth": 5, "5th": 5,
    "sixth": 6, "6th": 6,
    "seventh": 7, "7th": 7,
    "eighth": 8, "8th": 8,
    "ninth": 9, "9th": 9,
    "tenth": 10, "10th": 10,
    "last": -1,
}
STOP_WORDS = frozenset({
    "the", "a", "an", "on", "in", "of", "to", "at", "for", "please",
    "that", "this", "it", "one", "item", "element", "named", "called",
    "labeled", "with", "page", "screen", "window", "click", "open",
    "press", "tap", "select", "go", "switch", "my", "current",
})

_REF_RE = re.compile(r'^@(?:"([^"]+)"|\'([^\']+)\'|(t\d+)|(\S+))$')
_ACT_LINE_REF_RE = re.compile(r'@(?:"([^"]+)"|\'([^\']+)\'|(t\d+)\b)')

DEFAULT_MIN_VISION_CONFIDENCE = 0.65
MAX_EMPTY_VISION_RETRIES = 2
EMPTY_VISION_BACKOFF_S: tuple[float, ...] = (0.08, 0.16)
_LAST_VISION_CALL_USAGE: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar(
    "_LAST_VISION_CALL_USAGE",
    default=None,
)
_POOLED_ASYNC_OPENAI_CLIENTS: dict[tuple[str, str, str, int], Any] = {}


class AdaptiveVisionSizer:
    """Steps down image max-edge when a local vision model is slow (Opensky commit 0bbcf10, MIT).

    If a local provider (ollama, lmstudio, llama, local, monstarx) takes longer than
    `slow_threshold_s` (default 30s) to process a full-size frame, subsequent frames for
    that `(provider, model)` pair are capped at `reduced_edge` (1024px) to halve latency.
    """

    LOCAL_PROVIDERS = frozenset({"ollama", "lmstudio", "llama", "local", "monstarx", "mlx", "vllm"})

    def __init__(
        self,
        *,
        default_edge: int = 1920,
        reduced_edge: int = 1024,
        slow_threshold_s: float = 30.0,
    ) -> None:
        self.default_edge = max(320, int(default_edge))
        self.reduced_edge = max(320, min(self.default_edge, int(reduced_edge)))
        self.slow_threshold_s = max(1.0, float(slow_threshold_s))
        self._downscaled: set[tuple[str, str]] = set()

    def is_local_provider(self, provider: str) -> bool:
        return str(provider or "").strip().lower() in self.LOCAL_PROVIDERS

    def max_edge_for(self, provider: str, model: str) -> int:
        key = (str(provider or "").strip().lower(), str(model or "").strip().lower())
        if key in self._downscaled:
            return self.reduced_edge
        return self.default_edge

    def record_latency(self, provider: str, model: str, elapsed_s: float) -> bool:
        """Record call duration. Returns True if this triggered downscaling."""
        pkey = str(provider or "").strip().lower()
        mkey = str(model or "").strip().lower()
        if not self.is_local_provider(pkey):
            return False
        if float(elapsed_s) > self.slow_threshold_s:
            self._downscaled.add((pkey, mkey))
            return True
        return False

    def reset(self) -> None:
        self._downscaled.clear()


adaptive_vision_sizer = AdaptiveVisionSizer()


class EmptyVisionResponseError(RuntimeError):
    """Raised when a Vision LLM returns an empty response after bounded retries (at most 2 retries)."""

    def __init__(
        self,
        *,
        provider: str = "",
        model: str = "",
        attempts: int = 3,
        cause: str = "empty_message_content",
        failed_phase: str = "vision_grounder",
        usage: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.provider = str(provider or "vision_provider")
        self.model = str(model or "vision_model")
        self.attempts = int(attempts)
        self.cause = str(cause or "empty_message_content")
        self.failed_phase = str(failed_phase or "vision_grounder")
        self.usage = dict(usage or {})
        super().__init__(
            f"Vision unavailable in phase {self.failed_phase!r}: provider {self.provider!r} "
            f"(model {self.model!r}) returned an empty response after {self.attempts} attempts "
            f"({max(0, self.attempts - 1)} retries; cause={self.cause})."
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "vision_unavailable",
            "reason": "empty_vision_response_after_bounded_retry",
            "failed_phase": self.failed_phase,
            "provider": self.provider,
            "model": self.model,
            "attempts": self.attempts,
            "retries": max(0, self.attempts - 1),
            "max_retries": MAX_EMPTY_VISION_RETRIES,
            "cause": self.cause,
        }


def _extract_chat_content_text(message_obj: Any) -> str:
    """Extract text cleanly whether ``message.content`` is a string or a list of multimodal content blocks."""
    if message_obj is None:
        return ""
    raw = getattr(message_obj, "content", None) if not isinstance(message_obj, Mapping) else message_obj.get("content")
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        parts: list[str] = []
        for blk in raw:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, Mapping):
                txt = blk.get("text") or blk.get("content") or ""
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
            else:
                txt = getattr(blk, "text", "")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        return "\n".join(parts).strip()
    return ""


def _get_pooled_async_openai_client(pkey: str, api_key: str, base_url: Optional[str], timeout_s: float = 15.0) -> Any:
    """Reuse an AsyncOpenAI HTTP/TLS connection pool within the active event loop."""
    import hashlib
    from openai import AsyncOpenAI

    loop_id = id(asyncio.get_running_loop())
    key_hash = hashlib.sha256(api_key.encode("utf-8", errors="ignore")).hexdigest()[:12]
    pool_key = (pkey, str(base_url or ""), key_hash, loop_id)
    existing = _POOLED_ASYNC_OPENAI_CLIENTS.get(pool_key)
    if existing is not None:
        return existing
    if len(_POOLED_ASYNC_OPENAI_CLIENTS) >= 16:
        _POOLED_ASYNC_OPENAI_CLIENTS.clear()
    kwargs: dict[str, Any] = {"api_key": api_key, "timeout": timeout_s}
    if base_url:
        kwargs["base_url"] = base_url
    client = AsyncOpenAI(**kwargs)
    _POOLED_ASYNC_OPENAI_CLIENTS[pool_key] = client
    return client


@dataclass(frozen=True)
class AXElement:
    role: str
    label: str
    x: int
    y: int
    width: int
    height: int
    display_id: str = ""
    owner: str = ""
    subrole: str = ""
    is_frontmost: bool = False
    tree_path: str = ""


@dataclass(frozen=True)
class ResolvedTarget:
    x: int
    y: int
    label: str
    via: str  # "ax" | "vision" | "ref"
    role: str = ""
    display_id: str = ""
    score: float = 1.0
    ms: float = 0.0
    width: int = 0
    height: int = 0
    tree_path: str = ""
    match_status: str = "unique"  # "unique" | "ambiguous" | "missing"
    candidate_count: int = 1
    candidates: tuple[dict[str, Any], ...] = ()
    vision_description: str = ""
    origin_via: str = ""


def _norm_words(text: str) -> list[str]:
    out: list[str] = []
    for w in re.findall(r"[a-z0-9]+", (text or "").lower()):
        out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def _display_for_point(displays: Sequence[Any], x: int, y: int) -> Optional[Any]:
    for d in displays:
        if int(d.x) <= x < int(d.x) + int(d.width) and int(d.y) <= y < int(d.y) + int(d.height):
            return d
    return None


def _candidate_summary(el: AXElement, score: float) -> dict[str, Any]:
    w = max(0, int(el.width))
    h = max(0, int(el.height))
    rx = int(el.x) - w // 2
    ry = int(el.y) - h // 2
    conf = round(min(0.99, max(0.35, float(score) / 4.2)), 3)
    return {
        "label": el.label,
        "role": el.role,
        "x": int(el.x),
        "y": int(el.y),
        "width": w,
        "height": h,
        "bbox": {"x": rx, "y": ry, "width": w, "height": h},
        "display_id": str(el.display_id),
        "score": round(float(score), 3),
        "confidence": conf,
        "tree_path": el.tree_path or f"{el.owner or 'App'} > {el.role}[{el.label!r}]",
    }


def format_ambiguity_question(query: str, candidates: Sequence[Mapping[str, Any]]) -> str:
    """Build one concise clarifying question naming the competing credible candidates."""
    parts: list[str] = []
    for idx, cand in enumerate(list(candidates)[:5], start=1):
        lbl = str(cand.get("label") or query).strip()
        role = str(cand.get("role") or "").strip()
        bbox = cand.get("bbox") if isinstance(cand.get("bbox"), Mapping) else {}
        x = cand.get("x", bbox.get("x", "?"))
        y = cand.get("y", bbox.get("y", "?"))
        ref = str(cand.get("ref") or "").strip()
        ref_tag = f" [@{ref}]" if ref else ""
        role_tag = f", {role}" if role and role != "vision_grounded" else ""
        parts.append(f"({idx}) {lbl!r} at ({x}, {y}{role_tag}){ref_tag}")
    joined = ", ".join(parts[:-1]) + (f", or {parts[-1]}" if len(parts) > 1 else (parts[0] if parts else query))
    return f'Multiple elements match "{query}": {joined}. Which one should I use?'


def rank_ax_elements(
    elements: Sequence[AXElement],
    query: str,
    *,
    correction_memory: Optional[Any] = None,
    app_owner: str = "",
) -> tuple[Optional[tuple[AXElement, float]], str, list[dict[str, Any]]]:
    """Rank AX elements and classify match uniqueness (unique | ambiguous | missing)."""
    raw_words = _norm_words(query)
    if not raw_words:
        return None, "missing", []

    def _extract_tokens(words: Sequence[str]) -> tuple[Optional[int], set[str], list[str]]:
        ord_val: Optional[int] = None
        roles: set[str] = set()
        content: list[str] = []
        for tok in words:
            if ord_val is None and tok in ORDINALS:
                ord_val = ORDINALS[tok]
                continue
            if tok in ROLE_HINTS:
                roles.update(ROLE_HINTS[tok])
                continue
            if tok in STOP_WORDS:
                continue
            content.append(tok)
        return ord_val, roles, content

    # Separate "<primary target> in/inside/within <app or site>" qualifiers (e.g. "Compose button in Gmail")
    # so container context boosts matching windows without letting unrelated tabs matching only "Gmail" win.
    container_words: list[str] = []
    loc_parts = re.split(r"\b(?:in|inside|within)\b", query or "", flags=re.IGNORECASE)
    if len(loc_parts) >= 2:
        head_text = " ".join(loc_parts[:-1]).strip()
        tail_text = loc_parts[-1].strip()
        h_ord, h_roles, h_content = _extract_tokens(_norm_words(head_text))
        t_ord, t_roles, t_content = _extract_tokens(_norm_words(tail_text))
        if h_content and t_content and t_ord is None and not t_roles:
            ordinal = h_ord
            wanted_roles = h_roles
            content_words = h_content
            container_words = t_content
        else:
            ordinal, wanted_roles, content_words = _extract_tokens(raw_words)
    else:
        ordinal, wanted_roles, content_words = _extract_tokens(raw_words)

    if not content_words:
        # Preserve action-word button labels such as "Open", "Select", or "Go" when no other content noun exists.
        content_words = [
            w
            for w in raw_words
            if w not in ORDINALS
            and w not in ROLE_HINTS
            and w not in {"the", "a", "an", "on", "in", "of", "to", "at", "for", "please", "that", "this", "it", "my"}
        ]

    raw_word_set = set(raw_words)
    explicit_button_only = bool(raw_word_set & {"button", "btn"}) and not bool(raw_word_set & {"tab", "radio"})

    # Finding 4 / Criterion 7: Positional row/email resolution from the AX tree.
    # Webmail UIs (including Mailshot) often render inbox rows as wide row-shaped AXButton / AXLink /
    # AXRow / AXListItem elements whose labels contain sender + subject + snippet rather than the
    # literal words "email" or "row". When the query asks for a generic email/message/list row
    # (optionally with an ordinal like "top", "first", "latest", "second"), resolve against actual
    # row-shaped AX elements sorted top-to-bottom. If no row-shaped elements exist in the tree,
    # fall through to normal scoring so missing-row refusals (with near-misses) are preserved.
    _ROW_QUERY_CORE = {"email", "emails", "mail", "message", "messages", "thread", "row", "rows", "entry"}
    _ROW_QUERY_GENERIC = (
        _ROW_QUERY_CORE
        | {"inbox", "list", "item", "items", "top", "most", "topmost", "first", "second", "third", "fourth", "fifth", "latest", "newest", "last", "the", "a", "an", "in", "of", "on", "open", "click", "select", "from"}
    )
    if (raw_word_set & _ROW_QUERY_CORE) and raw_word_set.issubset(_ROW_QUERY_GENERIC):
        row_cands: list[AXElement] = []
        for el in elements:
            if el.role in TEXT_ROLES:
                continue
            if not (el.label or "").strip():
                continue
            is_explicit_row = el.role in ("AXRow", "AXListItem") and el.width >= 200 and 24 <= el.height <= 140
            is_wide_web_row = (
                el.role in ("AXButton", "AXLink", "AXGroup")
                and ("AXWebArea" in (el.tree_path or "") or el.is_frontmost)
                and el.width >= 400
                and 32 <= el.height <= 140
                and el.y >= 180
                and len(el.label.strip()) >= 20
            )
            if is_explicit_row or is_wide_web_row:
                row_cands.append(el)
        if row_cands:
            row_cands.sort(key=lambda e: (e.y, -e.width, e.x))
            dedup_rows: list[AXElement] = []
            for rc in row_cands:
                if dedup_rows and abs(rc.y - dedup_rows[-1].y) <= 12:
                    if rc.width > dedup_rows[-1].width:
                        dedup_rows[-1] = rc
                else:
                    dedup_rows.append(rc)

            row_ord: Optional[int] = None
            if raw_word_set & {"top", "topmost", "first", "latest", "newest"} or "top-most" in (query or "").lower():
                row_ord = 0
            elif "second" in raw_word_set:
                row_ord = 1
            elif "third" in raw_word_set:
                row_ord = 2
            elif "fourth" in raw_word_set:
                row_ord = 3
            elif "fifth" in raw_word_set:
                row_ord = 4
            elif "last" in raw_word_set:
                row_ord = len(dedup_rows) - 1

            def _row_dict(rel: AXElement, sc: float) -> dict[str, Any]:
                return {
                    "label": rel.label,
                    "role": rel.role,
                    "x": int(rel.x),
                    "y": int(rel.y),
                    "width": int(rel.width),
                    "height": int(rel.height),
                    "display_id": rel.display_id,
                    "owner": rel.owner,
                    "tree_path": rel.tree_path or f"{rel.owner or 'App'} > {rel.role}[{rel.label!r}]",
                    "score": round(sc, 3),
                }

            if row_ord is not None and 0 <= row_ord < len(dedup_rows):
                chosen_row = dedup_rows[row_ord]
                return (chosen_row, 0.94), "unique", [_row_dict(chosen_row, 0.94)]
            if row_ord is None and len(dedup_rows) == 1:
                chosen_row = dedup_rows[0]
                return (chosen_row, 0.92), "unique", [_row_dict(chosen_row, 0.92)]
            if row_ord is None and len(dedup_rows) >= 2:
                return None, "ambiguous", [_row_dict(r, 0.88) for r in dedup_rows[:8]]

    scored: list[tuple[float, AXElement]] = []
    joined_query = "".join(content_words)

    for el in elements:
        el_words = _norm_words(el.label)
        el_joined = "".join(el_words)
        is_browser_tab = (
            el.role == "AXTab"
            or el.subrole == "AXTabButton"
            or (el.role == "AXRadioButton" and "AXTabGroup" in (el.tree_path or ""))
        )
        if explicit_button_only and is_browser_tab:
            role_match = False
        else:
            role_match = bool(
                wanted_roles and (el.role in wanted_roles or (el.subrole == "AXTabButton" and "AXTab" in wanted_roles))
            )

        if content_words:
            if not el_words:
                continue
            hits = 0.0
            for qw in content_words:
                if qw in el_words:
                    hits += 1.0
                elif any(ew.startswith(qw) or (len(qw) >= 3 and qw in ew) for ew in el_words):
                    hits += 0.75
                elif len(qw) >= 3 and qw in el_joined:
                    hits += 0.65
            if hits <= 0.0:
                continue
            coverage = hits / float(len(content_words))
            if coverage < 0.5 and not (len(joined_query) >= 4 and joined_query in el_joined):
                continue
            score = coverage * 2.0
            # Concise-label precision tie-breaker: exact short control labels ("Compose") outrank 12-word tab titles.
            score += 0.30 * min(1.0, hits / float(max(1, len(el_words))))
            if joined_query and joined_query == el_joined:
                score += 1.5
            elif joined_query and joined_query in el_joined:
                score += 0.8
            if container_words:
                ctx_set = set(_norm_words(f"{el.owner} {el.tree_path} {el.label}"))
                ctx_hits = sum(
                    1.0
                    for cw in container_words
                    if cw in ctx_set or any(tw.startswith(cw) or (len(cw) >= 3 and cw in tw) for tw in ctx_set)
                )
                if ctx_hits > 0:
                    score += 0.45 * (ctx_hits / float(len(container_words)))
            if wanted_roles and not (wanted_roles & TEXT_ROLES) and el.role in TEXT_ROLES:
                # Never match an AXTextField (e.g. browser address bar containing a URL) when
                # the query explicitly asks for a row, email, button, link, or tab.
                continue
            if role_match:
                score += 0.9
            elif wanted_roles and (el.role not in wanted_roles or (explicit_button_only and is_browser_tab)):
                score -= 0.15
            if (el.role in BUTTON_ROLES and not (explicit_button_only and is_browser_tab)) or el.role in TEXT_ROLES:
                score += 0.2
            if el.is_frontmost:
                score += 1.2
            if correction_memory is not None and el.label:
                try:
                    c_boost = float(
                        correction_memory.boost_for(app_owner or el.owner or "", query, el.label)
                    )
                    if c_boost > 0.0:
                        score += 0.85 * c_boost
                except Exception:
                    pass
            scored.append((score, el))
        elif wanted_roles and role_match:
            scored.append((2.2 if el.is_frontmost else 1.0, el))

    if not scored:
        return None, "missing", []

    if ordinal is not None:
        max_score = max(s for s, _ in scored)
        cohort_pairs = [(s, el) for s, el in scored if s >= max_score - 0.35]
        is_horizontal = bool(wanted_roles & {"AXTab", "AXRadioButton"})
        cohort_pairs.sort(key=(lambda p: (p[1].x, p[1].y)) if is_horizontal else (lambda p: (p[1].y, p[1].x)))
        if ordinal == -1:
            chosen_s, chosen_el = cohort_pairs[-1]
            return (chosen_el, max_score), "unique", [_candidate_summary(chosen_el, chosen_s)]
        idx = ordinal - 1
        if 0 <= idx < len(cohort_pairs):
            chosen_s, chosen_el = cohort_pairs[idx]
            return (chosen_el, max_score), "unique", [_candidate_summary(chosen_el, chosen_s)]
        # If content_words ALREADY narrowed cohort_pairs to a single strong semantic match
        # (e.g. "Mailshot tab (third from left)" where only 1 tab is named "Mailshot", and "third"
        # describes its position among all tabs in the tab bar), preserve that unique semantic match!
        if content_words and len(cohort_pairs) == 1 and max_score >= 1.8:
            chosen_s, chosen_el = cohort_pairs[0]
            if wanted_roles:
                same_owner_role_siblings = [
                    e
                    for e in elements
                    if (e.role in wanted_roles or (e.subrole == "AXTabButton" and "AXTab" in wanted_roles))
                    and (not chosen_el.owner or e.owner == chosen_el.owner)
                ]
                same_owner_role_siblings.sort(key=(lambda e: (e.x, e.y)) if is_horizontal else (lambda e: (e.y, e.x)))
                if 0 <= idx < len(same_owner_role_siblings):
                    sib = same_owner_role_siblings[idx]
                    if math.hypot(sib.x - chosen_el.x, sib.y - chosen_el.y) <= 24.0 or _norm_words(sib.label) == _norm_words(chosen_el.label):
                        return (chosen_el, max_score), "unique", [_candidate_summary(chosen_el, chosen_s)]
            return (chosen_el, max_score), "unique", [_candidate_summary(chosen_el, chosen_s)]
        return None, "missing", [_candidate_summary(el, s) for s, el in cohort_pairs[:5]]

    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best_el = scored[0]
    if best_score < 1.0:
        return None, "missing", []

    # Identify spatially distinct competing candidates (>16 px apart) within 0.25 of best_score
    distinct_top: list[tuple[float, AXElement]] = [(best_score, best_el)]
    for sc, cand_el in scored[1:]:
        if sc < best_score - 0.25:
            break
        if all(math.hypot(cand_el.x - prev_el.x, cand_el.y - prev_el.y) > 16.0 for _, prev_el in distinct_top):
            distinct_top.append((sc, cand_el))

    cands = [_candidate_summary(el, sc) for sc, el in distinct_top[:5]]
    status = "ambiguous" if len(distinct_top) > 1 else "unique"
    return (best_el, best_score), status, cands


def score_ax_elements(
    elements: Sequence[AXElement],
    query: str,
) -> Optional[tuple[AXElement, float]]:
    """Rank AX elements against a natural-language target description."""
    return rank_ax_elements(elements, query)[0]


_CHROMIUM_AX_ENABLED_PIDS: set[int] = set()


def _enable_app_web_accessibility(ax_module: Any, app_el: Any, pid: int) -> None:
    """Enable Chromium/Electron web DOM accessibility tree exposure once per PID."""
    if pid in _CHROMIUM_AX_ENABLED_PIDS:
        return
    _CHROMIUM_AX_ENABLED_PIDS.add(pid)
    setter = getattr(ax_module, "AXUIElementSetAttributeValue", None)
    if not callable(setter):
        return
    for attr in ("AXManualAccessibility", "AXEnhancedUserInterface"):
        try:
            setter(app_el, attr, True)
        except Exception:
            pass


_BATCH_AX_ATTRS: tuple[str, ...] = (
    "AXRole",
    "AXSubrole",
    "AXPosition",
    "AXSize",
    "AXTitle",
    "AXDescription",
    "AXPlaceholderValue",
    "AXHelp",
    "AXValue",
    "AXChildren",
)


def collect_macos_ax_elements(
    displays: Sequence[Any],
    *,
    max_windows: int = 4,
    max_nodes_per_window: int = 160,
    frontmost_max_nodes: int = 900,
    max_elapsed_s: float = 0.75,
    ax_module: Any = None,
    quartz_module: Any = None,
    front_pid_override: Optional[int] = None,
    preferred_owner: str = "",
) -> list[AXElement]:
    """Read visible interactive AX elements across top windows on shared displays (macOS)."""
    if (sys.platform != "darwin" and ax_module is None) or not displays:
        return []
    try:
        AS = ax_module
        Q = quartz_module
        if AS is None:
            import ApplicationServices as AS  # type: ignore
        if Q is None:
            import Quartz as Q  # type: ignore
    except Exception:
        return []
    try:
        if not AS.AXIsProcessTrusted():
            return []
    except Exception:
        return []

    own_pid = os.getpid()
    front_pid = 0
    if front_pid_override is not None:
        front_pid = int(front_pid_override)
    else:
        try:
            import AppKit  # type: ignore

            front_app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            if front_app is not None:
                fpid = int(front_app.processIdentifier())
                if fpid != own_pid:
                    front_pid = fpid
        except Exception:
            pass
    try:
        wins = Q.CGWindowListCopyWindowInfo(
            Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
            Q.kCGNullWindowID,
        ) or []
    except Exception:
        return []

    # Front-to-back visible normal windows on opted-in displays (unique PIDs, capped)
    pids_seen: list[tuple[int, str]] = []
    seen_set: set[int] = set()
    for w in wins:
        try:
            if int(w.get("kCGWindowLayer", 0)) != 0:
                continue
            pid = int(w.get("kCGWindowOwnerPID") or 0)
            if not pid or pid == own_pid or pid in seen_set:
                continue
            b = w.get("kCGWindowBounds") or {}
            cx = int(float(b.get("X", 0)) + float(b.get("Width", 0)) / 2)
            cy = int(float(b.get("Y", 0)) + float(b.get("Height", 0)) / 2)
            if _display_for_point(displays, cx, cy) is None:
                continue
            seen_set.add(pid)
            pids_seen.append((pid, str(w.get("kCGWindowOwnerName") or "")))
            if len(pids_seen) >= max_windows:
                break
        except Exception:
            continue

    multi_copy = getattr(AS, "AXUIElementCopyMultipleAttributeValues", None)
    ax_val_get_type = getattr(AS, "AXValueGetType", None)
    ax_err_type = int(getattr(AS, "kAXValueAXErrorType", 5))

    def _attr(node: Any, name: str) -> Any:
        try:
            err, val = AS.AXUIElementCopyAttributeValue(node, name, None)
            return val if err == 0 else None
        except Exception:
            return None

    def _clean_multi_val(v: Any) -> Any:
        if v is None:
            return None
        if callable(ax_val_get_type):
            try:
                if ax_val_get_type(v) == ax_err_type:
                    return None
            except Exception:
                pass
        return v

    def _node_attrs(node: Any) -> tuple[str, str, Any, Any, str, str, str, str, Any, Any]:
        if callable(multi_copy):
            try:
                err, vals = multi_copy(node, _BATCH_AX_ATTRS, 0, None)
                if err == 0 and vals is not None and len(vals) == len(_BATCH_AX_ATTRS):
                    c = [_clean_multi_val(x) for x in vals]
                    return (
                        str(c[0] or ""),
                        str(c[1] or ""),
                        c[2],
                        c[3],
                        str(c[4] or ""),
                        str(c[5] or ""),
                        str(c[6] or ""),
                        str(c[7] or ""),
                        c[8],
                        c[9],
                    )
            except Exception:
                pass
        role_v = str(_attr(node, "AXRole") or "")
        sub_v = str(_attr(node, "AXSubrole") or "")
        children_v = _attr(node, "AXChildren")
        if role_v in INTERACTIVE_ROLES:
            return (
                role_v,
                sub_v,
                _attr(node, "AXPosition"),
                _attr(node, "AXSize"),
                str(_attr(node, "AXTitle") or ""),
                str(_attr(node, "AXDescription") or ""),
                str(_attr(node, "AXPlaceholderValue") or ""),
                str(_attr(node, "AXHelp") or ""),
                _attr(node, "AXValue"),
                children_v,
            )
        return (role_v, sub_v, None, None, "", "", "", "", None, children_v)

    t_start = time.monotonic()
    deadline = (t_start + float(max_elapsed_s)) if (max_elapsed_s and max_elapsed_s > 0) else 0.0
    pref_low = (preferred_owner or "").strip().casefold()
    # Sort preferred/frontmost apps first so they never get starved by background windows under deadline
    pids_seen.sort(
        key=lambda item: (
            0 if (pref_low and item[1] and pref_low in item[1].casefold()) else (1 if item[0] == front_pid else 2)
        )
    )
    elements: list[AXElement] = []
    for pid, owner in pids_seen:
        if deadline and time.monotonic() >= deadline:
            break
        try:
            is_front = (pid == front_pid)
            is_pref = bool(pref_low and owner and (pref_low == owner.casefold() or pref_low in owner.casefold()))
            node_budget = frontmost_max_nodes if (is_front or is_pref) else max_nodes_per_window
            app_el = AS.AXUIElementCreateApplication(pid)
            _enable_app_web_accessibility(AS, app_el, pid)
            ax_windows = _attr(app_el, "AXWindows") or []
            if not ax_windows:
                continue
            # Inspect up to 2 windows per app (focused/frontmost first)
            for ax_win in ax_windows[:2]:
                if deadline and time.monotonic() >= deadline:
                    break
                win_title = str(_attr(ax_win, "AXTitle") or "").strip()[:40]
                root_prefix = f"{owner or 'App'} > AXWindow[{win_title!r}]" if win_title else f"{owner or 'App'} > AXWindow"
                queue: deque[tuple[Any, str, bool]] = deque([(ax_win, root_prefix, False)])
                visited = 0
                while queue and visited < node_budget:
                    if deadline and (visited & 15) == 0 and time.monotonic() >= deadline:
                        break
                    node, cur_path, in_web_area = queue.popleft()
                    visited += 1
                    (
                        role,
                        subrole,
                        pos,
                        size,
                        t_str,
                        d_str,
                        ph_str,
                        hp_str,
                        val,
                        children,
                    ) = _node_attrs(node)
                    now_in_web = in_web_area or (role == "AXWebArea")
                    if role in INTERACTIVE_ROLES and pos is not None and size is not None:
                        ok_p, xy = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
                        ok_s, wh = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
                        if ok_p and ok_s and wh.width >= 6 and wh.height >= 6:
                            cx = int(xy.x + wh.width / 2.0)
                            cy = int(xy.y + wh.height / 2.0)
                            disp = _display_for_point(displays, cx, cy)
                            if disp is not None:
                                parts = [p.strip() for p in (t_str, d_str, ph_str, hp_str) if p and p.strip()]
                                if isinstance(val, str) and val.strip() and len(val.strip()) <= 80:
                                    parts.append(val.strip())
                                # Synthesize label from immediate AXStaticText/AXCell children for web rows/items
                                if not parts and children and role in ("AXRow", "AXListItem", "AXLink", "AXCell"):
                                    text_bits: list[str] = []
                                    for ch in list(children)[:12]:
                                        ch_r = str(_attr(ch, "AXRole") or "")
                                        if ch_r == "AXStaticText":
                                            ch_v = _attr(ch, "AXValue") or _attr(ch, "AXTitle") or _attr(ch, "AXDescription")
                                            if isinstance(ch_v, str) and ch_v.strip():
                                                text_bits.append(ch_v.strip())
                                        elif ch_r in ("AXCell", "AXGroup", "AXLink"):
                                            for gc in (_attr(ch, "AXChildren") or [])[:6]:
                                                if str(_attr(gc, "AXRole") or "") == "AXStaticText":
                                                    gc_v = _attr(gc, "AXValue") or _attr(gc, "AXTitle")
                                                    if isinstance(gc_v, str) and gc_v.strip():
                                                        text_bits.append(gc_v.strip())
                                        if len(text_bits) >= 5:
                                            break
                                    if text_bits:
                                        parts.extend(text_bits)
                                label = " ".join(dict.fromkeys(parts))[:160]
                                if label or role in TEXT_ROLES or role in ("AXTab", "AXRadioButton"):
                                    node_seg = f"{role}[{label[:48]!r}]" if label else role
                                    elements.append(
                                        AXElement(
                                            role=role,
                                            subrole=subrole,
                                            label=label,
                                            x=cx,
                                            y=cy,
                                            width=int(wh.width),
                                            height=int(wh.height),
                                            display_id=str(disp.display_id),
                                            owner=owner,
                                            is_frontmost=is_front,
                                            tree_path=f"{cur_path} > {node_seg}",
                                        )
                                    )
                    if children:
                        next_prefix = cur_path if role in ("AXWindow", "AXGroup", "") else f"{cur_path} > {role}"
                        child_slice = list(children)[:120]
                        if now_in_web or role in ("AXWebArea", "AXScrollArea"):
                            for ch in reversed(child_slice):
                                queue.appendleft((ch, next_prefix, now_in_web))
                        else:
                            for ch in child_slice:
                                queue.append((ch, next_prefix, False))
        except Exception:
            continue
    return elements


def _parse_json_object(text: str) -> Optional[dict[str, Any]]:
    raw = (text or "").strip()
    if not raw:
        return None
    # Strip <think>...</think> blocks emitted by reasoning / hybrid vision models
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
    # Strip markdown code fences if present
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    # Scan top-level JSON objects using raw_decode so nested candidate arrays parse intact
    decoder = json.JSONDecoder()
    found_spans: list[tuple[int, int, dict[str, Any]]] = []
    for idx, ch in enumerate(raw):
        if ch != "{":
            continue
        if any(s <= idx < e for s, e, _ in found_spans):
            continue
        try:
            obj, end_idx = decoder.raw_decode(raw, idx)
            if isinstance(obj, dict):
                found_spans.append((idx, end_idx, obj))
        except ValueError:
            continue
    if found_spans:
        return found_spans[-1][2]
    return None


def _cost_vendor_for_model(provider: str, model: str) -> str:
    """Map routed model IDs (e.g. OpenRouter deepseek/...) to their exact rate row in pricing.py."""
    m = (model or "").strip().lower()
    p = (provider or "").strip().lower()
    for vendor in ("deepseek", "gemini", "groq", "anthropic", "openai", "nvidia", "ollama"):
        if m.startswith(f"{vendor}/") or f"/{vendor}-" in m or m.startswith(f"{vendor}-"):
            return vendor
    return p


def resolve_cheap_text_model(settings: Optional[Mapping[str, Any]] = None) -> Optional[tuple[str, str]]:
    """Resolve Decisions' configured cheap text LLM (e.g. deepseek-v4.1-flash / gemini-flash) for stateless JSON gates."""
    from distr.core.settings import load_settings_from_db
    from distr.core.agent.tools.vision.vision_api import split_provider_model

    cfg = dict(settings) if isinstance(settings, Mapping) else (load_settings_from_db() or {})
    key_lookup = {
        "openai": "openai_key",
        "openrouter": "openrouter_key",
        "groq": "groq_key",
        "kilocode": "kilo_key",
        "gemini": "gemini_key",
        "nvidia": "nvidia_key",
        "deepseek": "openrouter_key",
    }
    excluded_tokens = ("whisper", "tts", "sdxl", "flux", "dall-e", "gpt-image", "realtime", "embedding", "seedance")
    candidate_pairs = (
        ("orchestrator_validator_provider", "orchestrator_validator_model"),
        ("step_runner_llm_provider", "step_runner_llm_model"),
        ("project_cli_low_model_provider", "project_cli_low_model"),
        ("conversational_llm_provider", "conversational_llm_model"),
        ("llm_provider", "llm_model"),
        ("vision_llm_provider", "vision_llm_model"),
    )
    for prov_k, mod_k in candidate_pairs:
        raw_p = str(cfg.get(prov_k) or "").strip()
        raw_m = str(cfg.get(mod_k) or "").strip()
        if not raw_p or not raw_m or raw_m.lower() == "auto":
            continue
        prov, mod = split_provider_model(raw_p, raw_m)
        pkey = prov.strip().lower()
        mlow = mod.strip().lower()
        if not pkey or not mlow or any(tok in mlow for tok in excluded_tokens):
            continue
        if pkey == "ollama":
            if cfg.get("ollama_enabled", True):
                return pkey, mod
            continue
        kfield = key_lookup.get(pkey)
        if kfield and (cfg.get(kfield) or cfg.get("openrouter_key")):
            return pkey, mod
    return None


async def _call_configured_cheap_text_model(
    prompt: str,
    *,
    max_tokens: int = 96,
    settings: Optional[Mapping[str, Any]] = None,
) -> tuple[str, dict[str, Any]]:
    """Call Decisions' configured cheap text LLM with a pure text prompt (never images or AX dumps)."""
    from distr.core.settings import load_settings_from_db
    from distr.core.agent.tools.vision.vision_api import openai_token_limit_param, swap_token_limit_param
    from distr.core.cost_ledger.pricing import estimate_provider_cost_usd
    from .diagnostic_log import estimate_text_tokens

    cfg = dict(settings) if isinstance(settings, Mapping) else (load_settings_from_db() or {})
    resolved = resolve_cheap_text_model(cfg)
    if not resolved:
        return "", {"provider": "", "model": "", "tokens_in": 0, "tokens_out": 0, "tokens_total": 0, "cost_usd": 0.0}
    provider, model = resolved
    pkey = provider.strip().lower()

    if pkey == "ollama":
        import urllib.request

        base_ollama = str(cfg.get("ollama_url") or "http://localhost:11434/").rstrip("/")
        payload_bytes = json.dumps(
            {
                "model": model,
                "stream": False,
                "options": {"num_predict": int(max_tokens), "temperature": 0.0},
                "messages": [{"role": "user", "content": prompt}],
            }
        ).encode("utf-8")

        def _post_ollama() -> tuple[str, int, int]:
            req = urllib.request.Request(
                f"{base_ollama}/api/chat",
                data=payload_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
            msg = ((body.get("message") or {}).get("content") or "").strip()
            tin = int(body.get("prompt_eval_count") or estimate_text_tokens(prompt))
            tout = int(body.get("eval_count") or estimate_text_tokens(msg))
            return msg, tin, tout

        content, tin, tout = await asyncio.to_thread(_post_ollama)
        return content, {
            "provider": "ollama",
            "model": model,
            "tokens_in": tin,
            "tokens_out": tout,
            "tokens_total": tin + tout,
            "cost_usd": 0.0,
        }

    if pkey in ("openai", "openrouter", "groq", "kilocode", "gemini", "nvidia", "deepseek"):
        from openai import AsyncOpenAI

        key_map = {
            "openai": ("openai_key", None),
            "openrouter": ("openrouter_key", "https://openrouter.ai/api/v1"),
            "deepseek": ("openrouter_key", "https://openrouter.ai/api/v1"),
            "groq": ("groq_key", "https://api.groq.com/openai/v1"),
            "kilocode": ("kilo_key", cfg.get("kilocode_url") or "https://ai-gateway.kilo.ai/api/v1"),
            "gemini": ("gemini_key", "https://generativelanguage.googleapis.com/v1beta/openai/"),
            "nvidia": ("nvidia_key", "https://integrate.api.nvidia.com/v1"),
        }
        kname, base_url = key_map[pkey]
        api_key = str(cfg.get(kname) or cfg.get("openrouter_key") or "").strip()
        if not api_key:
            return "", {"provider": pkey, "model": model, "tokens_in": 0, "tokens_out": 0, "tokens_total": 0, "cost_usd": 0.0}
        kwargs: dict[str, Any] = {"api_key": api_key, "timeout": 10.0}
        if base_url:
            kwargs["base_url"] = base_url
        client = AsyncOpenAI(**kwargs)
        create_kwargs: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            openai_token_limit_param(model): int(max_tokens),
        }
        if pkey in ("openrouter", "deepseek"):
            create_kwargs["extra_body"] = {"usage": {"include": True}}
        try:
            try:
                resp = await client.chat.completions.create(**create_kwargs)
            except Exception as first_err:
                if swap_token_limit_param(create_kwargs, str(first_err)):
                    resp = await client.chat.completions.create(**create_kwargs)
                else:
                    raise
            content = (resp.choices[0].message.content or "").strip()
            usage = getattr(resp, "usage", None)
            usage_dump = usage.model_dump() if (usage is not None and hasattr(usage, "model_dump")) else {}
            p_details = usage_dump.get("prompt_tokens_details") or {}
            c_details = usage_dump.get("completion_tokens_details") or {}
            tin = int(getattr(usage, "prompt_tokens", 0) or estimate_text_tokens(prompt))
            tout = int(getattr(usage, "completion_tokens", 0) or estimate_text_tokens(content))
            ttotal = int(getattr(usage, "total_tokens", 0) or (tin + tout))
            cread = int(p_details.get("cached_tokens") or 0)
            cwrite = int(p_details.get("cache_write_tokens") or 0)
            treason = int(c_details.get("reasoning_tokens") or 0)
            raw_reported = usage_dump.get("cost")
            reported_cost = float(raw_reported) if isinstance(raw_reported, (int, float)) else None
            vendor = _cost_vendor_for_model(pkey, model)
            cost = estimate_provider_cost_usd(
                provider=vendor,
                model=model,
                tokens_in=tin,
                tokens_out=tout,
                cache_read_tokens=cread,
                cache_write_tokens=cwrite,
                provider_reported_cost_usd=reported_cost,
            )
            return content, {
                "generation_id": str(getattr(resp, "id", "") or ""),
                "provider": pkey,
                "model": model,
                "cost_vendor": vendor,
                "tokens_in": tin,
                "tokens_out": tout,
                "tokens_total": ttotal,
                "cache_read_tokens": cread,
                "cache_write_tokens": cwrite,
                "reasoning_tokens": treason,
                "provider_reported_cost_usd": reported_cost,
                "cost_usd": cost,
            }
        finally:
            await client.close()
    return "", {"provider": pkey, "model": model, "tokens_in": 0, "tokens_out": 0, "tokens_total": 0, "cost_usd": 0.0}


async def _call_configured_vision_model_with_usage(
    image: Any,
    prompt: str,
    *,
    max_tokens: int = 512,
    settings: Optional[Mapping[str, Any]] = None,
) -> tuple[str, dict[str, Any]]:
    """Call Decisions' configured Vision LLM on an in-memory PIL image and return (content, exact_usage)."""
    import base64
    from io import BytesIO
    from distr.core.settings import load_settings_from_db
    from distr.core.agent.services.llm.image_utils import resolve_vision_model
    from distr.core.agent.tools.vision.vision_api import openai_token_limit_param, swap_token_limit_param
    from distr.core.cost_ledger.pricing import IMAGE_TOKENS_1920PX_ESTIMATE, estimate_provider_cost_usd
    from .diagnostic_log import estimate_text_tokens

    cfg = dict(settings) if isinstance(settings, Mapping) else (load_settings_from_db() or {})
    resolved = resolve_vision_model(cfg)
    if not resolved:
        return "", {"provider": "", "model": "", "tokens_in": 0, "tokens_out": 0, "tokens_total": 0, "image_tokens": 0, "cost_usd": 0.0}
    provider, model = resolved
    pkey = provider.strip().lower()

    buf = BytesIO()
    img = image.convert("RGB") if hasattr(image, "convert") else image
    effective_max_edge = adaptive_vision_sizer.max_edge_for(pkey, model)
    if max(img.size) > effective_max_edge:
        img = img.copy()
        img.thumbnail((effective_max_edge, effective_max_edge))
    img_w, img_h = getattr(img, "size", (1280, 720))
    img.save(buf, format="JPEG", quality=82, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    _vision_call_t0 = time.monotonic()

    if pkey in ("openai", "openrouter", "groq", "kilocode", "gemini", "nvidia"):
        key_map = {
            "openai": ("openai_key", None),
            "openrouter": ("openrouter_key", "https://openrouter.ai/api/v1"),
            "groq": ("groq_key", "https://api.groq.com/openai/v1"),
            "kilocode": ("kilo_key", cfg.get("kilocode_url") or "https://ai-gateway.kilo.ai/api/v1"),
            "gemini": ("gemini_key", "https://generativelanguage.googleapis.com/v1beta/openai/"),
            "nvidia": ("nvidia_key", "https://integrate.api.nvidia.com/v1"),
        }
        kname, base_url = key_map[pkey]
        api_key = str(cfg.get(kname) or cfg.get("openrouter_key") or "").strip()
        if not api_key:
            return "", {"provider": pkey, "model": model, "tokens_in": 0, "tokens_out": 0, "tokens_total": 0, "image_tokens": 0, "cost_usd": 0.0}
        client = _get_pooled_async_openai_client(pkey, api_key, base_url, timeout_s=15.0)
        text_est = estimate_text_tokens(prompt)
        est_img_toks = max(85, int(round((img_w * img_h) / (1920.0 * 1080.0) * IMAGE_TOKENS_1920PX_ESTIMATE)))
        total_tin = 0
        total_tout = 0
        total_ttotal = 0
        total_cread = 0
        total_cwrite = 0
        total_treason = 0
        total_cost = 0.0
        last_gen_id = ""
        last_img_toks = est_img_toks
        last_reported_cost: Optional[float] = None
        empty_cause = "empty_message_content"
        vendor = _cost_vendor_for_model(pkey, model)

        for attempt in range(MAX_EMPTY_VISION_RETRIES + 1):
            eff_prompt = (
                prompt
                if attempt == 0
                else (
                    "RETRY AFTER EMPTY RESPONSE: You MUST return a non-empty JSON object right now. "
                    "Do not spend your entire budget on hidden reasoning and do not emit blank content.\n\n"
                    + prompt
                )
            )
            eff_max_toks = max(int(max_tokens), 512) if attempt == 0 else max(int(max_tokens) * 3, 1536)
            create_kwargs: dict[str, Any] = {
                "model": model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": eff_prompt},
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        ],
                    }
                ],
                openai_token_limit_param(model): eff_max_toks,
            }
            if pkey == "openrouter":
                extra: dict[str, Any] = {
                    "usage": {"include": True},
                    "reasoning": {"effort": "none", "exclude": True},
                }
                create_kwargs["extra_body"] = extra
            try:
                resp = await client.chat.completions.create(**create_kwargs)
            except Exception as first_err:
                err_str = str(first_err)
                retried_param = swap_token_limit_param(create_kwargs, err_str)
                eb = create_kwargs.get("extra_body")
                if isinstance(eb, dict) and "reasoning" in eb and "reasoning" in err_str.lower():
                    eb.pop("reasoning", None)
                    retried_param = True
                if retried_param:
                    resp = await client.chat.completions.create(**create_kwargs)
                else:
                    raise
            choices = getattr(resp, "choices", None) or []
            content = _extract_chat_content_text(choices[0].message) if choices else ""
            finish_reason = str(getattr(choices[0], "finish_reason", "") or "") if choices else "no_choices"
            usage = getattr(resp, "usage", None)
            usage_dump = usage.model_dump() if (usage is not None and hasattr(usage, "model_dump")) else {}
            p_details = usage_dump.get("prompt_tokens_details") or {}
            c_details = usage_dump.get("completion_tokens_details") or {}
            tin = int(getattr(usage, "prompt_tokens", 0) or (text_est + est_img_toks))
            tout = int(getattr(usage, "completion_tokens", 0) or (estimate_text_tokens(content) if content else 0))
            ttotal = int(getattr(usage, "total_tokens", 0) or (tin + tout))
            img_toks = max(0, tin - text_est) if getattr(usage, "prompt_tokens", 0) else est_img_toks
            cread = int(p_details.get("cached_tokens") or 0)
            cwrite = int(p_details.get("cache_write_tokens") or 0)
            treason = int(c_details.get("reasoning_tokens") or 0)
            raw_reported = usage_dump.get("cost")
            reported_cost = float(raw_reported) if isinstance(raw_reported, (int, float)) else None
            cost = estimate_provider_cost_usd(
                provider=vendor,
                model=model,
                tokens_in=tin,
                tokens_out=tout,
                cache_read_tokens=cread,
                cache_write_tokens=cwrite,
                provider_reported_cost_usd=reported_cost,
            )
            total_tin += tin
            total_tout += tout
            total_ttotal += ttotal
            total_cread += cread
            total_cwrite += cwrite
            total_treason += treason
            total_cost += cost
            last_gen_id = str(getattr(resp, "id", "") or "")
            last_img_toks = img_toks
            if reported_cost is not None:
                last_reported_cost = (last_reported_cost or 0.0) + reported_cost

            if content:
                adaptive_vision_sizer.record_latency(pkey, model, time.monotonic() - _vision_call_t0)
                return content, {
                    "generation_id": last_gen_id,
                    "provider": pkey,
                    "model": model,
                    "cost_vendor": vendor,
                    "tokens_in": total_tin,
                    "tokens_out": total_tout,
                    "tokens_total": total_ttotal,
                    "image_tokens": last_img_toks,
                    "effective_max_edge": effective_max_edge,
                    "cache_read_tokens": total_cread,
                    "cache_write_tokens": total_cwrite,
                    "reasoning_tokens": total_treason,
                    "provider_reported_cost_usd": last_reported_cost,
                    "cost_usd": total_cost,
                    "attempts": attempt + 1,
                    "retries": attempt,
                }

            empty_cause = (
                f"reasoning_tokens_exhausted_finish_{finish_reason}"
                if treason > 0
                else (f"empty_content_finish_{finish_reason}" if finish_reason else "empty_message_content")
            )
            logger.warning(
                "Vision model %s/%s returned empty content on attempt %d/%d (cause=%s)",
                pkey,
                model,
                attempt + 1,
                MAX_EMPTY_VISION_RETRIES + 1,
                empty_cause,
            )
            if attempt < MAX_EMPTY_VISION_RETRIES:
                backoff_s = EMPTY_VISION_BACKOFF_S[min(attempt, len(EMPTY_VISION_BACKOFF_S) - 1)]
                await asyncio.sleep(backoff_s)

        usage_err = {
            "generation_id": last_gen_id,
            "provider": pkey,
            "model": model,
            "cost_vendor": vendor,
            "tokens_in": total_tin,
            "tokens_out": total_tout,
            "tokens_total": total_ttotal,
            "image_tokens": last_img_toks,
            "cache_read_tokens": total_cread,
            "cache_write_tokens": total_cwrite,
            "reasoning_tokens": total_treason,
            "provider_reported_cost_usd": last_reported_cost,
            "cost_usd": total_cost,
            "attempts": MAX_EMPTY_VISION_RETRIES + 1,
            "retries": MAX_EMPTY_VISION_RETRIES,
            "empty_cause": empty_cause,
        }
        _LAST_VISION_CALL_USAGE.set(usage_err)
        raise EmptyVisionResponseError(
            provider=pkey,
            model=model,
            attempts=MAX_EMPTY_VISION_RETRIES + 1,
            cause=empty_cause,
            usage=usage_err,
        )
    return "", {"provider": pkey, "model": model, "tokens_in": 0, "tokens_out": 0, "tokens_total": 0, "image_tokens": 0, "cost_usd": 0.0}


async def _call_configured_vision_model(
    image: Any,
    prompt: str,
    *,
    max_tokens: int = 512,
) -> str:
    """Call Decisions' configured Vision LLM on an in-memory PIL image."""
    content, usage = await _call_configured_vision_model_with_usage(image, prompt, max_tokens=max_tokens)
    _LAST_VISION_CALL_USAGE.set(usage)
    return content


def parse_act_line(line: str) -> Optional[tuple[str, dict[str, Any]]]:
    """Parse one FreeFall-style command line for ``act(lines)``.

    Examples:
        click @"Pro Silva Cowbell tab"  -> ("click", {"action": "click", "target": "Pro Silva Cowbell tab"})
        double @"Happy Birthday email"  -> ("click", {"action": "double_click", "target": "Happy Birthday email"})
        right_click @t1                 -> ("click", {"action": "right_click", "target": "@t1"})
        scroll @"inbox list" 0 5        -> ("scroll", {"target": "inbox list", "direction": "down", "amount": 5})
        type "hello world"              -> ("type_text", {"text": "hello world"})
        press cmd+l                     -> ("press_keys", {"keys": "cmd,l"})
        wait 300                        -> ("wait", {"ms": 300})
    """
    raw = (line or "").strip()
    if not raw:
        return None
    # Strip leading bullet/numbering if a model adds one
    raw = re.sub(r"^(?:[-*•>]+\s*|\d+[.)]\s+)", "", raw).strip()
    if not raw:
        return None

    m_verb = re.match(r"^([A-Za-z_]+)\b(.*)$", raw)
    if not m_verb:
        return None
    verb = m_verb.group(1).lower()
    rest = m_verb.group(2).strip()

    if verb in ("click", "double", "double_click", "right", "right_click", "move", "hover"):
        action = {
            "click": "click",
            "double": "double_click",
            "double_click": "double_click",
            "right": "right_click",
            "right_click": "right_click",
            "move": "move",
            "hover": "move",
        }[verb]
        ambig_override = ""
        m_pol = re.search(r"(?:--on-ambiguity=|on_ambiguity=)(act|ask|stop)\b", rest, flags=re.IGNORECASE)
        if m_pol:
            ambig_override = m_pol.group(1).lower()
            rest = (rest[: m_pol.start()] + rest[m_pol.end() :]).strip()
        extra_ambig = {"on_ambiguity": ambig_override} if ambig_override else {}
        # Numbered Set-of-Mark badge: "click #7", "double badge 7", "right_click badge=7"
        m_badge = re.match(r"^(?:#|badge[=\s]+)(\d{1,3})\b", rest, flags=re.IGNORECASE)
        if m_badge:
            return ("click", {"action": action, "badge": int(m_badge.group(1)), **extra_ambig})
        m_ref = _ACT_LINE_REF_RE.search(rest)
        if m_ref:
            target_str = m_ref.group(1) or m_ref.group(2) or f"@{m_ref.group(3)}"
            return ("click", {"action": action, "target": target_str, **extra_ambig})
        # Fallback: raw numeric normalized or 0..1000 coordinates
        nums = re.findall(r"-?\d+(?:\.\d+)?", rest)
        if len(nums) >= 2:
            nx, ny = float(nums[0]), float(nums[1])
            if nx > 1.0 or ny > 1.0:
                nx, ny = nx / 1000.0, ny / 1000.0
            return ("click", {"action": action, "norm_x": nx, "norm_y": ny})
        if rest:
            return ("click", {"action": action, "target": rest.strip("\"' "), **extra_ambig})
        return None

    if verb == "scroll":
        target_str = ""
        m_ref = _ACT_LINE_REF_RE.search(rest)
        if m_ref:
            target_str = m_ref.group(1) or m_ref.group(2) or f"@{m_ref.group(3)}"
            rest = rest[m_ref.end():].strip()
        badge_num: Optional[int] = None
        m_badge = re.search(r"(?:#|badge[=\s]+)(\d{1,3})\b", rest, flags=re.IGNORECASE)
        if m_badge:
            badge_num = int(m_badge.group(1))
            rest = (rest[: m_badge.start()] + rest[m_badge.end() :]).strip()
        direction = "down"
        amount = 3
        low = rest.lower()
        for d in ("up", "down", "left", "right"):
            if re.search(rf"\b{d}\b", low):
                direction = d
                break
        nums = [int(float(n)) for n in re.findall(r"-?\d+(?:\.\d+)?", rest)]
        if len(nums) >= 2:
            dx, dy = nums[-2], nums[-1]
            if abs(dy) >= abs(dx) and dy != 0:
                direction = "down" if dy > 0 else "up"
                amount = max(1, min(12, abs(dy)))
            elif dx != 0:
                direction = "right" if dx > 0 else "left"
                amount = max(1, min(12, abs(dx)))
        elif len(nums) == 1:
            amount = max(1, min(12, abs(nums[0])))
        out: dict[str, Any] = {"direction": direction, "amount": amount}
        if badge_num is not None:
            out["badge"] = badge_num
        if target_str:
            out["target"] = target_str
        return ("scroll", out)

    if verb == "type":
        try:
            parts = shlex.split(rest)
            text = parts[0] if parts else rest.strip("\"'")
        except ValueError:
            text = rest.strip("\"'")
        text = text.replace("\\n", "\n").replace("\\t", "\t")
        return ("type_text", {"text": text}) if text else None

    if verb in ("press", "key", "hotkey"):
        keys = rest.strip("\"' ").replace("+", ",")
        return ("press_keys", {"keys": keys}) if keys else None

    if verb == "wait":
        nums = re.findall(r"\d+", rest)
        ms = max(50, min(3000, int(nums[0]))) if nums else 300
        return ("wait", {"ms": ms})

    return None


class LiveTargetResolver:
    """2-stage dynamic target resolver (macOS AX tree -> Vision Grounding model)."""

    def __init__(
        self,
        displays: Sequence[Any],
        *,
        display_bounds: Optional[Mapping[str, int]] = None,
        get_latest_frame: Optional[Callable[[], Any]] = None,
        get_active_display_frame: Optional[Callable[[], Optional[tuple[Any, Mapping[str, int], str]]]] = None,
        get_other_display_frames: Optional[Callable[[Optional[str]], Sequence[tuple[Any, Mapping[str, int], str]]]] = None,
        ax_collector: Optional[Callable[[Sequence[Any]], Sequence[AXElement]]] = None,
        vision_caller: Optional[Callable[[Any, str], Any]] = None,
        ambiguity_policy: str = "ask",
        min_vision_confidence: float = DEFAULT_MIN_VISION_CONFIDENCE,
        correction_memory: Optional[Any] = None,
        auto_zoom_threshold: float = 0.72,
    ) -> None:
        self.displays = tuple(displays)
        self.display_bounds = dict(display_bounds) if display_bounds else None
        self._get_latest_frame = get_latest_frame
        self._get_active_display_frame = get_active_display_frame
        self._get_other_display_frames = get_other_display_frames
        self._ax_collector = ax_collector
        self._vision_caller = vision_caller
        self.ambiguity_policy = ambiguity_policy if ambiguity_policy in ("act", "ask", "stop") else "ask"
        self.min_vision_confidence = max(0.0, min(1.0, float(min_vision_confidence)))
        self._correction_memory = correction_memory
        self._auto_zoom_threshold = max(0.0, min(1.0, float(auto_zoom_threshold)))
        self._refs: dict[str, ResolvedTarget] = {}
        self._ref_counter = 0
        self._recent_cache: dict[str, tuple[float, ResolvedTarget]] = {}
        self._last_ambiguous_targets: list[ResolvedTarget] = []
        self._cache_ttl_s = 8.0
        self.last_resolution_info: dict[str, Any] = {}
        self.last_vision_usage: dict[str, Any] = {}
        self.last_vision_error: Optional[dict[str, Any]] = None
        self.last_ax_elements: tuple[AXElement, ...] = ()
        self.last_tree_scan_ms: float = 0.0
        self.last_vision_ms: float = 0.0

    async def _invoke_vision_with_bounded_retry(
        self,
        img: Any,
        prompt: str,
        *,
        failed_phase: str = "vision_grounder",
    ) -> str:
        """Invoke ``self._vision_caller`` or ``_call_configured_vision_model`` with at most 2 bounded retries."""
        import inspect as _inspect

        self.last_vision_error = None
        vision_fn = self._vision_caller or _call_configured_vision_model
        attempts = 0
        for attempt in range(MAX_EMPTY_VISION_RETRIES + 1):
            attempts = attempt + 1
            eff_prompt = (
                prompt
                if attempt == 0
                else (
                    "RETRY AFTER EMPTY RESPONSE: Return a non-empty JSON object immediately.\n\n"
                    + prompt
                )
            )
            _LAST_VISION_CALL_USAGE.set(None)
            try:
                res = vision_fn(img, eff_prompt)
                raw_reply = await res if _inspect.isawaitable(res) else res
            except EmptyVisionResponseError as exc:
                exc.failed_phase = failed_phase
                self.last_vision_usage = dict(exc.usage)
                self.last_vision_error = exc.to_dict()
                raise

            if isinstance(raw_reply, tuple) and len(raw_reply) == 2 and isinstance(raw_reply[1], Mapping):
                reply_str = str(raw_reply[0] or "").strip()
                v_usage = dict(raw_reply[1])
                v_usage["attempts"] = attempts
                v_usage["retries"] = attempt
                self.last_vision_usage = v_usage
            else:
                reply_str = str(raw_reply or "").strip()
                ctx_u = _LAST_VISION_CALL_USAGE.get()
                if isinstance(ctx_u, Mapping):
                    u_copy = dict(ctx_u)
                    u_copy.setdefault("attempts", attempts)
                    u_copy.setdefault("retries", attempt)
                    self.last_vision_usage = u_copy
                else:
                    self.last_vision_usage = {"attempts": attempts, "retries": attempt}

            if reply_str:
                return reply_str

            # If vision_fn was _call_configured_vision_model, it already executed its own bounded retries before returning/raising.
            if self._vision_caller is None:
                break
            if attempt < MAX_EMPTY_VISION_RETRIES:
                backoff_s = EMPTY_VISION_BACKOFF_S[min(attempt, len(EMPTY_VISION_BACKOFF_S) - 1)]
                await asyncio.sleep(backoff_s)

        err = EmptyVisionResponseError(
            provider=str(self.last_vision_usage.get("provider") or "custom_vision_caller"),
            model=str(self.last_vision_usage.get("model") or "vision_grounder"),
            attempts=attempts,
            cause="empty_message_content",
            failed_phase=failed_phase,
            usage=self.last_vision_usage,
        )
        self.last_vision_error = err.to_dict()
        raise err

    def invalidate_cache(self) -> None:
        """Clear cached element coordinates after a mutating screen action."""
        self._recent_cache.clear()

    def register_ref(self, found: ResolvedTarget) -> str:
        self._ref_counter += 1
        ref = f"t{self._ref_counter}"
        self._refs[ref] = found
        return ref

    async def resolve(
        self,
        target: str,
        *,
        ambiguity_policy: Optional[str] = None,
        preloaded_ax_elements: Optional[Sequence[AXElement]] = None,
        cached_frame: Any = None,
    ) -> Optional[ResolvedTarget]:
        """Resolve a ref (@t1) or natural-language description to desktop (x, y)."""
        raw = (target or "").strip()
        eff_policy = (
            ambiguity_policy
            if ambiguity_policy in ("act", "ask", "stop")
            else self.ambiguity_policy
        )
        self.last_vision_usage = {}
        self.last_vision_error = None
        self.last_tree_scan_ms = 0.0
        self.last_vision_ms = 0.0
        self.last_resolution_info = {
            "query": raw,
            "targeting_source": "fallback",
            "match_status": "missing",
            "candidate_count": 0,
            "candidates": [],
            "vision_description": "",
            "tree_path": "",
            "ambiguity_policy": eff_policy,
            "tree_attempted": False,
            "tree_element_count": 0,
            "tree_fallback_reason": "",
        }
        if not raw:
            return None
        m = _REF_RE.match(raw)
        if m:
            if m.group(3):
                ref_key = m.group(3)
                ref_hit = self._refs.get(ref_key)
                if ref_hit is not None:
                    orig = ref_hit.origin_via or ref_hit.via
                    src = "tree" if orig == "ax" else ("vision" if orig == "vision" else "fallback")
                    res_ref = ResolvedTarget(
                        x=ref_hit.x,
                        y=ref_hit.y,
                        label=ref_hit.label,
                        via="ref",
                        role=ref_hit.role,
                        display_id=ref_hit.display_id,
                        width=ref_hit.width,
                        height=ref_hit.height,
                        tree_path=ref_hit.tree_path or f"@{ref_key}",
                        match_status=ref_hit.match_status,
                        candidate_count=ref_hit.candidate_count,
                        candidates=ref_hit.candidates,
                        vision_description=ref_hit.vision_description,
                        origin_via=orig,
                    )
                    self.last_resolution_info = {
                        "query": raw,
                        "targeting_source": src,
                        "match_status": res_ref.match_status,
                        "candidate_count": res_ref.candidate_count,
                        "candidates": list(res_ref.candidates),
                        "vision_description": res_ref.vision_description,
                        "tree_path": res_ref.tree_path,
                        "ambiguity_policy": eff_policy,
                    }
                    if res_ref.match_status == "ambiguous" and eff_policy in ("ask", "stop"):
                        return None
                    return res_ref
            raw = (m.group(1) or m.group(2) or m.group(4) or raw).strip()

        t0 = time.monotonic()
        # Check if this query directly disambiguates the just-asked candidate set (by ordinal or distinct label words)
        if self._last_ambiguous_targets:
            q_words = _norm_words(raw)
            ord_choice: Optional[int] = None
            for w in q_words:
                if w in ORDINALS:
                    ord_choice = ORDINALS[w]
                    break
            chosen_ambig: Optional[ResolvedTarget] = None
            if ord_choice is not None:
                if ord_choice == -1:
                    chosen_ambig = self._last_ambiguous_targets[-1]
                elif 1 <= ord_choice <= len(self._last_ambiguous_targets):
                    chosen_ambig = self._last_ambiguous_targets[ord_choice - 1]
            else:
                q_content = [w for w in q_words if w not in STOP_WORDS]
                if q_content:
                    cand_matches: list[tuple[int, ResolvedTarget]] = []
                    for at in self._last_ambiguous_targets:
                        at_words = set(_norm_words(at.label))
                        hits = sum(1 for w in q_content if w in at_words)
                        if hits > 0:
                            cand_matches.append((hits, at))
                    if cand_matches:
                        cand_matches.sort(key=lambda pair: pair[0], reverse=True)
                        if len(cand_matches) == 1 or cand_matches[0][0] > cand_matches[1][0]:
                            chosen_ambig = cand_matches[0][1]
            if chosen_ambig is not None:
                self._last_ambiguous_targets = []
                orig = chosen_ambig.origin_via or chosen_ambig.via
                src = "tree" if orig == "ax" else ("vision" if orig == "vision" else "fallback")
                resolved_choice = ResolvedTarget(
                    x=chosen_ambig.x,
                    y=chosen_ambig.y,
                    label=chosen_ambig.label,
                    via=chosen_ambig.via,
                    role=chosen_ambig.role,
                    display_id=chosen_ambig.display_id,
                    score=chosen_ambig.score,
                    ms=round((time.monotonic() - t0) * 1000.0, 1),
                    width=chosen_ambig.width,
                    height=chosen_ambig.height,
                    tree_path=chosen_ambig.tree_path,
                    match_status="unique",
                    candidate_count=1,
                    candidates=chosen_ambig.candidates[:1],
                    vision_description=chosen_ambig.vision_description,
                    origin_via=orig,
                )
                self.last_resolution_info = {
                    "query": raw,
                    "targeting_source": src,
                    "match_status": "unique",
                    "candidate_count": 1,
                    "candidates": list(resolved_choice.candidates),
                    "vision_description": resolved_choice.vision_description,
                    "tree_path": resolved_choice.tree_path,
                    "ambiguity_policy": eff_policy,
                    "disambiguated_from_prior_ask": True,
                }
                return resolved_choice

        cache_key = " ".join(_norm_words(raw))
        if cache_key and cache_key in self._recent_cache:
            ts, cached = self._recent_cache[cache_key]
            if (t0 - ts) <= self._cache_ttl_s:
                orig = cached.origin_via or cached.via
                self.last_resolution_info = {
                    "query": raw,
                    "targeting_source": "tree" if orig == "ax" else ("vision" if orig == "vision" else "fallback"),
                    "match_status": cached.match_status,
                    "candidate_count": cached.candidate_count,
                    "candidates": list(cached.candidates),
                    "vision_description": cached.vision_description,
                    "tree_path": cached.tree_path,
                    "ambiguity_policy": eff_policy,
                }
                if cached.match_status == "ambiguous" and eff_policy in ("ask", "stop"):
                    return None
                return cached
            self._recent_cache.pop(cache_key, None)

        # Stage 1: instant macOS Accessibility tree scan (<30 ms, zero API cost)
        tree_fallback_reason = "no_ax_match"
        tree_el_count = 0
        try:
            t_ax0 = time.monotonic()
            if preloaded_ax_elements is not None:
                ax_elements = list(preloaded_ax_elements)
            else:
                ax_fn = self._ax_collector or collect_macos_ax_elements
                ax_elements = list(await asyncio.to_thread(ax_fn, self.displays))
            self.last_ax_elements = tuple(ax_elements)
            self.last_tree_scan_ms = round((time.monotonic() - t_ax0) * 1000.0, 2)
            tree_el_count = len(ax_elements)
            self.last_resolution_info["tree_attempted"] = True
            self.last_resolution_info["tree_element_count"] = tree_el_count
            self.last_resolution_info["tree_scan_ms"] = self.last_tree_scan_ms
            hit, match_status, cand_dicts = rank_ax_elements(
                ax_elements,
                raw,
                correction_memory=self._correction_memory,
            )
            if hit is not None:
                el, score = hit
                tpath = el.tree_path or f"{el.owner or 'App'} > {el.role}[{(el.label or raw)!r}]"
                if match_status == "ambiguous" and len(cand_dicts) >= 2:
                    ambig_targets: list[ResolvedTarget] = []
                    enriched_cands: list[dict[str, Any]] = []
                    for cdict in cand_dicts:
                        c_target = ResolvedTarget(
                            x=int(cdict["x"]),
                            y=int(cdict["y"]),
                            label=str(cdict.get("label") or raw),
                            via="ax",
                            role=str(cdict.get("role") or ""),
                            display_id=str(cdict.get("display_id") or ""),
                            score=float(cdict.get("score") or score),
                            width=int(cdict.get("width") or 0),
                            height=int(cdict.get("height") or 0),
                            tree_path=str(cdict.get("tree_path") or tpath),
                            match_status="unique",
                            candidate_count=1,
                            candidates=(dict(cdict),),
                            origin_via="ax",
                        )
                        ref_id = self.register_ref(c_target)
                        ec = {**cdict, "ref": ref_id}
                        enriched_cands.append(ec)
                        ambig_targets.append(c_target)
                    cand_dicts = enriched_cands
                    self._last_ambiguous_targets = ambig_targets
                else:
                    self._last_ambiguous_targets = []
                self.last_resolution_info = {
                    "query": raw,
                    "targeting_source": "tree",
                    "match_status": match_status,
                    "candidate_count": len(cand_dicts) or 1,
                    "candidates": cand_dicts,
                    "vision_description": "",
                    "tree_path": tpath,
                    "ambiguity_policy": eff_policy,
                    "tree_attempted": True,
                    "tree_element_count": tree_el_count,
                    "tree_scan_ms": self.last_tree_scan_ms,
                    "tree_fallback_reason": "",
                    **(
                        {"clarification_question": format_ambiguity_question(raw, cand_dicts)}
                        if match_status == "ambiguous"
                        else {}
                    ),
                }
                if match_status == "ambiguous" and eff_policy in ("ask", "stop"):
                    return None
                res = ResolvedTarget(
                    x=int(el.x),
                    y=int(el.y),
                    label=el.label or raw,
                    via="ax",
                    role=el.role,
                    display_id=el.display_id,
                    score=score,
                    ms=round((time.monotonic() - t0) * 1000.0, 1),
                    width=int(el.width),
                    height=int(el.height),
                    tree_path=tpath,
                    match_status=match_status,
                    candidate_count=len(cand_dicts) or 1,
                    candidates=tuple(cand_dicts),
                    origin_via="ax",
                )
                if cache_key:
                    self._recent_cache[cache_key] = (time.monotonic(), res)
                return res
            tree_fallback_reason = "ax_tree_empty" if tree_el_count == 0 else "no_unique_ax_match_for_query"
            self.last_resolution_info["tree_fallback_reason"] = tree_fallback_reason
        except Exception as exc:
            tree_fallback_reason = f"ax_scan_exception:{type(exc).__name__}"
            self.last_resolution_info["tree_attempted"] = True
            self.last_resolution_info["tree_fallback_reason"] = tree_fallback_reason
            logger.debug("LiveTargetResolver AX stage skipped: %s", exc)

        # Stage 2: Vision Grounding model returning candidate arrays with bounding regions + confidence
        prompt = (
            f'Locate ALL visible UI elements matching "{raw}" on this screenshot. '
            "Coordinates use a 0-1000 grid where (0,0) is top-left and (1000,1000) is bottom-right. "
            "Return a candidate array where every match carries its label or description, "
            "bounding region [xmin, ymin, xmax, ymax] on the 0-1000 grid, and confidence in 0.0..1.0. "
            "Do not guess low-confidence elements; return an empty array if absent. "
            'Reply ONLY with JSON: {"candidates": [{"label": "<short name or description>", '
            '"bbox": [<xmin>, <ymin>, <xmax>, <ymax>], "confidence": <0.0..1.0>}]} '
            'or {"candidates": []}.'
        )

        def _rescued_grid(val: float, raw_val: Any) -> float:
            if (
                0.0 < val <= 1.0
                and "." in str(raw_val)
                and not (val == 1.0 and isinstance(raw_val, int))
            ):
                return val * 1000.0
            return val

        def _parse_single_vision_candidate(
            item: Mapping[str, Any],
            bounds: Mapping[str, int],
            *,
            require_explicit_confidence: bool,
        ) -> Optional[dict[str, Any]]:
            raw_conf = item.get("confidence", item.get("score"))
            if raw_conf is None or isinstance(raw_conf, bool):
                if require_explicit_confidence:
                    conf = 0.0
                else:
                    conf = 0.85
            else:
                try:
                    conf = float(raw_conf)
                except (TypeError, ValueError):
                    conf = 0.0
            if not math.isfinite(conf):
                conf = 0.0
            conf = max(0.0, min(1.0, conf))

            gx1: Optional[float] = None
            gy1: Optional[float] = None
            gx2: Optional[float] = None
            gy2: Optional[float] = None

            raw_box = item.get("bbox") if item.get("bbox") is not None else (item.get("region") if item.get("region") is not None else item.get("bounds"))
            if isinstance(raw_box, (list, tuple)) and len(raw_box) >= 4:
                vals = [float(raw_box[i]) for i in range(4)]
                if all(0.0 <= v <= 1.0 for v in vals) and any("." in str(raw_box[i]) for i in range(4)):
                    vals = [v * 1000.0 for v in vals]
                gx1, gy1, gx2, gy2 = min(vals[0], vals[2]), min(vals[1], vals[3]), max(vals[0], vals[2]), max(vals[1], vals[3])
            elif isinstance(raw_box, Mapping):
                if "xmin" in raw_box and "ymin" in raw_box and "xmax" in raw_box and "ymax" in raw_box:
                    vals = [float(raw_box["xmin"]), float(raw_box["ymin"]), float(raw_box["xmax"]), float(raw_box["ymax"])]
                    if all(0.0 <= v <= 1.0 for v in vals):
                        vals = [v * 1000.0 for v in vals]
                    gx1, gy1, gx2, gy2 = min(vals[0], vals[2]), min(vals[1], vals[3]), max(vals[0], vals[2]), max(vals[1], vals[3])
                elif "x" in raw_box and "y" in raw_box:
                    cx_g = _rescued_grid(float(raw_box["x"]), raw_box["x"])
                    cy_g = _rescued_grid(float(raw_box["y"]), raw_box["y"])
                    w_g = float(raw_box.get("width", raw_box.get("w", 24.0)) or 24.0)
                    h_g = float(raw_box.get("height", raw_box.get("h", 24.0)) or 24.0)
                    if 0.0 < w_g <= 1.0 and "." in str(raw_box.get("width", raw_box.get("w", ""))):
                        w_g *= 1000.0
                    if 0.0 < h_g <= 1.0 and "." in str(raw_box.get("height", raw_box.get("h", ""))):
                        h_g *= 1000.0
                    gx1, gy1, gx2, gy2 = cx_g - w_g * 0.5, cy_g - h_g * 0.5, cx_g + w_g * 0.5, cy_g + h_g * 0.5
            elif isinstance(item.get("box_2d"), (list, tuple)) and len(item["box_2d"]) >= 4:
                b2 = [float(item["box_2d"][i]) for i in range(4)]
                if all(0.0 <= v <= 1.0 for v in b2) and any("." in str(item["box_2d"][i]) for i in range(4)):
                    b2 = [v * 1000.0 for v in b2]
                gy1, gx1, gy2, gx2 = min(b2[0], b2[2]), min(b2[1], b2[3]), max(b2[0], b2[2]), max(b2[1], b2[3])

            raw_x, raw_y = item.get("x"), item.get("y")
            if (raw_x is None or raw_y is None) and isinstance(item.get("point"), (list, tuple)) and len(item["point"]) >= 2:
                raw_x, raw_y = item["point"][0], item["point"][1]

            if gx1 is not None and gy1 is not None and gx2 is not None and gy2 is not None:
                gx = (gx1 + gx2) * 0.5 if raw_x is None else _rescued_grid(float(raw_x), raw_x)
                gy = (gy1 + gy2) * 0.5 if raw_y is None else _rescued_grid(float(raw_y), raw_y)
                gw_grid = max(2.0, abs(gx2 - gx1))
                gh_grid = max(2.0, abs(gy2 - gy1))
            elif raw_x is not None and raw_y is None or raw_x is None and raw_y is not None:
                return None
            elif raw_x is not None and raw_y is not None:
                gx = float(raw_x)
                gy = float(raw_y)
                if (
                    0.0 < gx <= 1.0
                    and 0.0 < gy <= 1.0
                    and ("." in str(raw_x) or "." in str(raw_y))
                    and not (gx == 1.0 and gy == 1.0 and isinstance(raw_x, int) and isinstance(raw_y, int))
                ):
                    gx *= 1000.0
                    gy *= 1000.0
                gw_grid = float(item.get("w", item.get("width", 24.0)) or 24.0)
                gh_grid = float(item.get("h", item.get("height", 24.0)) or 24.0)
                gx1 = max(0.0, gx - gw_grid * 0.5)
                gy1 = max(0.0, gy - gh_grid * 0.5)
                gx2 = min(1000.0, gx + gw_grid * 0.5)
                gy2 = min(1000.0, gy + gh_grid * 0.5)
            else:
                return None

            if not (0.0 <= gx <= 1000.0 and 0.0 <= gy <= 1000.0):
                return None
            bx = int(bounds["x"])
            by = int(bounds["y"])
            bw = max(1, int(bounds["width"]))
            bh = max(1, int(bounds["height"]))
            px = bx + int(round((gx / 1000.0) * (bw - 1)))
            py = by + int(round((gy / 1000.0) * (bh - 1)))
            disp = _display_for_point(self.displays, px, py)
            if disp is None:
                return None
            ew = max(4, int(round((gw_grid / 1000.0) * bw)))
            eh = max(4, int(round((gh_grid / 1000.0) * bh)))
            rx = px - ew // 2
            ry = py - eh // 2
            lbl = str(item.get("label") or item.get("description") or raw).strip() or raw
            # Finding 3: Reject container-sized vision boxes when the query asks for a row/email/item.
            _wants_row_target = bool(
                re.search(r"(?i)\b(row|email|message|thread|conversation|list\s*item|entry)\b", raw)
            )
            max_row_h = min(140, max(56, int(bh * 0.14)))
            is_container_sized_row = _wants_row_target and (
                eh > max_row_h
                or (ew * eh) > int(bw * bh * 0.10)
                or (ew > int(bw * 0.78) and eh > 64)
            )
            cand_out = {
                "label": lbl,
                "description": str(item.get("description") or lbl),
                "role": "vision_grounded",
                "x": px,
                "y": py,
                "width": ew,
                "height": eh,
                "bbox": {"x": rx, "y": ry, "width": ew, "height": eh},
                "grid_bbox": [round(float(gx1), 1), round(float(gy1), 1), round(float(gx2), 1), round(float(gy2), 1)],
                "display_id": str(disp.display_id),
                "confidence": round(conf, 3),
                "score": round(conf, 3),
                "tree_path": f"vision[{disp.display_id}]:bbox=({rx},{ry},{ew},{eh})",
            }
            if is_container_sized_row:
                cand_out["rejected_reason"] = (
                    f"container_sized_row_box({ew}x{eh} exceeds single-row bounds for {bw}x{bh})"
                )
            return cand_out

        async def _collect_vision_candidates(img: Any, bounds: Mapping[str, int]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            # Stage 1.5 (Basejump 100x): Check speculative pre-grounder cache (0 ms) and local
            # Apple Neural Engine Vision OCR (~15-25 ms, 0 cloud tokens) before calling cloud vision.
            if getattr(self, "_vision_caller", None) is None:
                try:
                    from distr.core.agent.services.live.ane_grounder import (
                        get_default_ane_grounder,
                        get_speculative_target_cache,
                        is_ane_grounder_available,
                    )

                    spec_hit = get_speculative_target_cache().lookup(raw)
                    local_hits = [spec_hit] if spec_hit is not None else []
                    if not local_hits and is_ane_grounder_available():
                        local_hits = await asyncio.to_thread(
                            get_default_ane_grounder().ground_target,
                            raw,
                            img,
                            bounds=bounds,
                            min_score=0.72,
                        )
                    if local_hits:
                        ane_cands: list[dict[str, Any]] = []
                        for lh in local_hits:
                            disp = _display_for_point(self.displays, lh.x, lh.y)
                            if disp is None:
                                continue
                            rx = lh.x - lh.width // 2
                            ry = lh.y - lh.height // 2
                            ane_cands.append(
                                {
                                    "label": lh.label,
                                    "description": lh.label,
                                    "role": "ane_ocr_grounded",
                                    "x": lh.x,
                                    "y": lh.y,
                                    "width": lh.width,
                                    "height": lh.height,
                                    "bbox": {"x": rx, "y": ry, "width": lh.width, "height": lh.height},
                                    "display_id": str(disp.display_id),
                                    "confidence": lh.confidence,
                                    "score": lh.confidence,
                                    "tree_path": f"ane_ocr[{disp.display_id}]:bbox=({rx},{ry},{lh.width},{lh.height})",
                                }
                            )
                        if ane_cands:
                            self.last_resolution_info["targeting_source"] = "ane_ocr"
                            self.last_resolution_info["ane_ocr_ms"] = round(local_hits[0].ocr_ms, 2)
                            self.last_resolution_info["tree_attempted"] = True
                            self.last_resolution_info["tree_element_count"] = tree_el_count
                            self.last_resolution_info["tree_fallback_reason"] = tree_fallback_reason
                            return ane_cands, []
                except Exception as ane_exc:
                    logger.debug("LiveTargetResolver local ANE OCR stage skipped: %s", ane_exc)

            self.last_resolution_info["targeting_source"] = "vision"
            self.last_resolution_info["vision_description"] = raw
            self.last_resolution_info["tree_attempted"] = True
            self.last_resolution_info["tree_element_count"] = tree_el_count
            self.last_resolution_info["tree_fallback_reason"] = tree_fallback_reason
            t_v0 = time.monotonic()
            try:
                reply = await self._invoke_vision_with_bounded_retry(img, prompt)
            finally:
                self.last_vision_ms += round((time.monotonic() - t_v0) * 1000.0, 2)
                self.last_resolution_info["vision_ms"] = round(self.last_vision_ms, 2)
                if self.last_vision_usage:
                    self.last_resolution_info["vision_usage"] = dict(self.last_vision_usage)
                if self.last_vision_error:
                    self.last_resolution_info["vision_error"] = dict(self.last_vision_error)
            parsed = _parse_json_object(str(reply or ""))
            if not parsed:
                return [], []
            raw_items: list[tuple[Mapping[str, Any], bool]] = []
            if isinstance(parsed.get("candidates"), Sequence) and not isinstance(parsed.get("candidates"), (str, bytes)):
                for entry in parsed["candidates"]:
                    if isinstance(entry, Mapping):
                        raw_items.append((entry, True))
            elif parsed.get("found"):
                raw_items.append((parsed, False))
            else:
                return [], []

            credible_list: list[dict[str, Any]] = []
            rejected_low: list[dict[str, Any]] = []
            for entry, req_conf in raw_items:
                cand = _parse_single_vision_candidate(entry, bounds, require_explicit_confidence=req_conf)
                if cand is None:
                    continue
                if cand.get("rejected_reason"):
                    rejected_low.append(cand)
                    continue
                if float(cand["confidence"]) < self.min_vision_confidence:
                    rejected_low.append(cand)
                    continue
                # Deduplicate overlapping boxes with the same normalized label
                is_dup = False
                for existing in credible_list:
                    if (
                        math.hypot(cand["x"] - existing["x"], cand["y"] - existing["y"]) <= 16.0
                        and _norm_words(cand["label"]) == _norm_words(existing["label"])
                    ):
                        if cand["confidence"] > existing["confidence"]:
                            existing.update(cand)
                        is_dup = True
                        break
                if not is_dup:
                    if getattr(self, "_vision_caller", None) is None:
                        try:
                            from distr.core.agent.services.live.ane_grounder import verify_patch_matches_target

                            ok_patch, seen_txt = await asyncio.to_thread(
                                verify_patch_matches_target,
                                raw,
                                img,
                                x=int(cand["x"]),
                                y=int(cand["y"]),
                                bounds=bounds,
                            )
                            if not ok_patch:
                                cand["rejected_reason"] = f"ane_preclick_mismatch(seen={seen_txt!r},query={raw!r})"
                                rejected_low.append(cand)
                                continue
                        except Exception:
                            pass
                    credible_list.append(cand)

            credible_list.sort(key=lambda c: float(c["confidence"]), reverse=True)
            return credible_list, rejected_low

        def _finalize_vision_candidates(
            credible: list[dict[str, Any]],
            rejected_low: list[dict[str, Any]],
            via_tag: str,
        ) -> tuple[bool, Optional[ResolvedTarget]]:
            """Apply the three-way confidence + ambiguity rule to Stage 2 candidates.

            Returns ``(terminal, resolved_target_or_none)`` where ``terminal=True`` means
            either >=1 credible candidate was found (unique or ambiguous) so further fallback
            frames should not override it.
            """
            if not credible:
                self._last_ambiguous_targets = []
                self.last_resolution_info = {
                    "query": raw,
                    "targeting_source": "vision",
                    "match_status": "missing",
                    "candidate_count": 0,
                    "candidates": [],
                    "rejected_low_confidence_count": len(rejected_low),
                    "rejected_low_confidence_candidates": rejected_low[:5],
                    "vision_description": raw,
                    "tree_path": "",
                    "ambiguity_policy": eff_policy,
                    "vision_usage": dict(self.last_vision_usage),
                }
                return False, None

            if len(credible) == 1:
                self._last_ambiguous_targets = []
                top = credible[0]
                v_res = ResolvedTarget(
                    x=int(top["x"]),
                    y=int(top["y"]),
                    label=str(top["label"]),
                    via=via_tag,
                    role="vision_grounded",
                    display_id=str(top["display_id"]),
                    score=float(top["confidence"]),
                    ms=round((time.monotonic() - t0) * 1000.0, 1),
                    width=int(top["width"]),
                    height=int(top["height"]),
                    tree_path=str(top["tree_path"]),
                    match_status="unique",
                    candidate_count=1,
                    candidates=(top,),
                    vision_description=raw,
                    origin_via="vision",
                )
                self.last_resolution_info = {
                    "query": raw,
                    "targeting_source": "vision",
                    "match_status": "unique",
                    "candidate_count": 1,
                    "candidates": [top],
                    "rejected_low_confidence_count": len(rejected_low),
                    "vision_description": raw,
                    "tree_path": v_res.tree_path,
                    "ambiguity_policy": eff_policy,
                    "vision_usage": dict(self.last_vision_usage),
                }
                if cache_key:
                    self._recent_cache[cache_key] = (time.monotonic(), v_res)
                return True, v_res

            # Multiple credible candidates -> register per-candidate refs and enforce ambiguity policy
            ambig_targets: list[ResolvedTarget] = []
            enriched: list[dict[str, Any]] = []
            for cdict in credible[:5]:
                ct = ResolvedTarget(
                    x=int(cdict["x"]),
                    y=int(cdict["y"]),
                    label=str(cdict["label"]),
                    via=via_tag,
                    role="vision_grounded",
                    display_id=str(cdict["display_id"]),
                    score=float(cdict["confidence"]),
                    ms=round((time.monotonic() - t0) * 1000.0, 1),
                    width=int(cdict["width"]),
                    height=int(cdict["height"]),
                    tree_path=str(cdict["tree_path"]),
                    match_status="unique",
                    candidate_count=1,
                    candidates=(dict(cdict),),
                    vision_description=raw,
                    origin_via="vision",
                )
                ref_id = self.register_ref(ct)
                ec = {**cdict, "ref": ref_id}
                enriched.append(ec)
                ambig_targets.append(ct)

            self._last_ambiguous_targets = ambig_targets
            question = format_ambiguity_question(raw, enriched)
            top = enriched[0]
            self.last_resolution_info = {
                "query": raw,
                "targeting_source": "vision",
                "match_status": "ambiguous",
                "candidate_count": len(credible),
                "candidates": enriched,
                "rejected_low_confidence_count": len(rejected_low),
                "vision_description": raw,
                "tree_path": str(top["tree_path"]),
                "ambiguity_policy": eff_policy,
                "clarification_question": question,
                "vision_usage": dict(self.last_vision_usage),
            }
            if eff_policy in ("ask", "stop"):
                return True, None
            v_ambig = ResolvedTarget(
                x=int(top["x"]),
                y=int(top["y"]),
                label=str(top["label"]),
                via=via_tag,
                role="vision_grounded",
                display_id=str(top["display_id"]),
                score=float(top["confidence"]),
                ms=round((time.monotonic() - t0) * 1000.0, 1),
                width=int(top["width"]),
                height=int(top["height"]),
                tree_path=str(top["tree_path"]),
                match_status="ambiguous",
                candidate_count=len(credible),
                candidates=tuple(enriched),
                vision_description=raw,
                origin_via="vision",
            )
            if cache_key:
                self._recent_cache[cache_key] = (time.monotonic(), v_ambig)
            return True, v_ambig

        all_rejected_low: list[dict[str, Any]] = []
        checked_active_did: Optional[str] = None
        if len(self.displays) > 1 and self._get_active_display_frame is not None:
            try:
                active_snap = await asyncio.to_thread(self._get_active_display_frame)
                if active_snap is not None:
                    act_img, act_bounds, act_did = active_snap
                    checked_active_did = str(act_did) if act_did is not None else None
                    if act_img is not None and act_bounds:
                        cred, rej = await _collect_vision_candidates(act_img, act_bounds)
                        all_rejected_low.extend(rej)
                        if cred:
                            _, v_out = _finalize_vision_candidates(cred, all_rejected_low, "vision")
                            return v_out
            except Exception as exc:
                logger.debug("LiveTargetResolver active-display vision grounding skipped: %s", exc)

        if len(self.displays) > 1 and self._get_other_display_frames is not None:
            try:
                other_snaps = await asyncio.to_thread(self._get_other_display_frames, checked_active_did)
                if other_snaps:
                    results = await asyncio.gather(
                        *[
                            _collect_vision_candidates(o_img, o_bounds)
                            for o_img, o_bounds, _ in other_snaps
                            if o_img is not None and o_bounds
                        ],
                        return_exceptions=True,
                    )
                    merged_cred: list[dict[str, Any]] = []
                    for item in results:
                        if isinstance(item, tuple) and len(item) == 2:
                            c_list, r_list = item
                            merged_cred.extend(c_list)
                            all_rejected_low.extend(r_list)
                    if merged_cred:
                        merged_cred.sort(key=lambda c: float(c["confidence"]), reverse=True)
                        _, v_out = _finalize_vision_candidates(merged_cred, all_rejected_low, "vision")
                        return v_out
            except Exception as exc:
                logger.debug("LiveTargetResolver other-display vision grounding skipped: %s", exc)

        frame = cached_frame
        if frame is None and self._get_latest_frame is not None:
            frame = await asyncio.to_thread(self._get_latest_frame)
        if frame is None or not self.display_bounds:
            if all_rejected_low:
                _finalize_vision_candidates([], all_rejected_low, "vision")
            return None
        try:
            cred, rej = await _collect_vision_candidates(frame, self.display_bounds)
            all_rejected_low.extend(rej)
            # Automatic 1-shot close-up zoom retry for low-confidence hits on small targets
            seed_cand = (
                cred[0]
                if (len(cred) == 1 and float(cred[0].get("confidence", 1.0)) < self._auto_zoom_threshold)
                else (
                    rej[0]
                    if (not cred and rej and float(rej[0].get("confidence", 0.0)) >= 0.35)
                    else None
                )
            )
            if seed_cand is not None and self._auto_zoom_threshold > 0.0 and hasattr(frame, "size"):
                try:
                    from distr.core.agent.services.live.zoom_grounder import (
                        ZoomRegion,
                        crop_for_zoom,
                        translate_zoom_point,
                    )

                    bw = max(1, int(self.display_bounds.get("width") or frame.size[0]))
                    bh = max(1, int(self.display_bounds.get("height") or frame.size[1]))
                    bx = int(self.display_bounds.get("x") or 0)
                    by = int(self.display_bounds.get("y") or 0)
                    nx = int(round(((int(seed_cand["x"]) - bx) * 1000.0) / float(bw)))
                    ny = int(round(((int(seed_cand["y"]) - by) * 1000.0) / float(bh)))
                    zw, zh = 240, 240
                    zx = max(0, min(1000 - zw, nx - zw // 2))
                    zy = max(0, min(1000 - zh, ny - zh // 2))
                    z_region = ZoomRegion(x=zx, y=zy, w=zw, h=zh)
                    crop_res = crop_for_zoom(frame, z_region, quality=92)
                    z_bounds = {"x": 0, "y": 0, "width": 1000, "height": 1000}
                    z_cred, _ = await _collect_vision_candidates(crop_res.crop_image, z_bounds)
                    if z_cred:
                        top_z = z_cred[0]
                        if float(top_z["confidence"]) >= float(seed_cand.get("confidence", 0.0)):
                            fx_norm, fy_norm = translate_zoom_point(
                                float(top_z["x"]),
                                float(top_z["y"]),
                                z_region,
                                display_width=bw,
                                display_height=bh,
                            )
                            refined = dict(top_z)
                            refined["x"] = int(round(bx + (fx_norm * bw) / 1000.0))
                            refined["y"] = int(round(by + (fy_norm * bh) / 1000.0))
                            refined["display_id"] = str(seed_cand.get("display_id") or "")
                            refined["auto_zoomed"] = True
                            cred = [refined]
                except Exception as z_exc:
                    logger.debug("LiveTargetResolver auto-zoom retry skipped: %s", z_exc)
            _, v_out = _finalize_vision_candidates(cred, all_rejected_low, "vision")
            self.last_resolution_info["tree_attempted"] = True
            self.last_resolution_info["tree_element_count"] = tree_el_count
            self.last_resolution_info["tree_fallback_reason"] = tree_fallback_reason
            return v_out
        except EmptyVisionResponseError:
            self.last_resolution_info["targeting_source"] = "vision"
            self.last_resolution_info["match_status"] = "missing"
            self.last_resolution_info["tree_attempted"] = True
            self.last_resolution_info["tree_element_count"] = tree_el_count
            self.last_resolution_info["tree_fallback_reason"] = tree_fallback_reason
            return None
        except Exception as exc:
            logger.debug("LiveTargetResolver vision grounding failed: %s", exc)
            return None

    async def check(self, question: str, *, frame: Any = None) -> dict[str, Any]:
        """Answer a yes/no verification question about a screen frame (with bounded retry on empty vision response)."""
        q = (question or "").strip()
        if not q:
            return {"ok": False, "answer": "unverified", "unverified_reason": "empty_question", "detail": "Empty question."}
        eff_frame = frame
        if eff_frame is None and len(self.displays) > 1 and self._get_active_display_frame is not None:
            try:
                active_snap = await asyncio.to_thread(self._get_active_display_frame)
                if active_snap is not None and active_snap[0] is not None:
                    eff_frame = active_snap[0]
            except Exception:
                eff_frame = None
        if eff_frame is None and self._get_latest_frame is not None:
            eff_frame = await asyncio.to_thread(self._get_latest_frame)
        if eff_frame is None:
            return {
                "ok": False,
                "answer": "unverified",
                "unverified_reason": "no_screen_frame_available",
                "detail": "No screen frame captured yet.",
            }
        prompt = (
            f'Look at this screenshot and answer: "{q}". '
            'Reply ONLY with JSON: {"answer": "yes"|"no"|"unverified", "detail": "<under 15 words>"}.'
        )
        self.last_vision_usage = {}
        self.last_vision_error = None
        t_v0 = time.monotonic()
        try:
            reply = await self._invoke_vision_with_bounded_retry(
                eff_frame,
                prompt,
                failed_phase="vision_observation",
            )
            self.last_vision_ms = round((time.monotonic() - t_v0) * 1000.0, 2)
            parsed = _parse_json_object(str(reply or ""))
            if parsed:
                ans = str(parsed.get("answer") or "").strip().lower()
                det = str(parsed.get("detail") or "").strip()
                if ans in ("yes", "no"):
                    return {"ok": True, "answer": ans, "detail": det}
                if ans in ("unclear", "unverified"):
                    return {
                        "ok": True,
                        "answer": "unverified",
                        "unverified_reason": det or "vision_model_reported_inconclusive",
                        "detail": det or "Vision check could not confirm yes or no from visible pixels.",
                    }
            return {
                "ok": True,
                "answer": "unverified",
                "unverified_reason": "unparseable_vision_json",
                "detail": f"Vision response was non-JSON: {str(reply or '')[:120]}",
            }
        except EmptyVisionResponseError as exc:
            self.last_vision_ms = round((time.monotonic() - t_v0) * 1000.0, 2)
            return {
                "ok": False,
                "answer": "vision_unavailable",
                "vision_empty": True,
                "failed_phase": exc.failed_phase,
                "vision_error": exc.to_dict(),
                "detail": str(exc),
            }
        except Exception as exc:
            self.last_vision_ms = round((time.monotonic() - t_v0) * 1000.0, 2)
            return {
                "ok": False,
                "answer": "unverified",
                "unverified_reason": f"vision_exception:{type(exc).__name__}",
                "detail": str(exc),
            }
