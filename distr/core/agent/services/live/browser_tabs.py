"""Find named Chromium tabs without exposing page contents or browsing history."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata


BROWSERS = {
    "Brave Browser": {"brave", "bravebrowser"},
    "Google Chrome": {"chrome", "googlechrome"},
    "Chromium": {"chromium"},
    "Microsoft Edge": {"edge", "microsoftedge"},
}


def key(value):
    return "".join(ch for ch in unicodedata.normalize("NFKC", value).casefold() if ch.isalnum())


def spoken_tab(text):
    """Only override a coordinate guess for an explicit tab request or known site."""
    text = " ".join(text.casefold().replace("’", "'").strip(" .!?,").split())
    text = re.sub(r"^(?:hey |okay )?(?:carl|karl|decisions),? ", "", text)
    # A spoken tab position is a hint, never authority to select by index.
    text = re.sub(r" (?:that's|that is) in front of me$", "", text)
    text = re.sub(
        r",? (?:that's|that is|which is) (?:like )?(?:the )?"
        r"(?:first|second|third|fourth|fifth|[0-9]+(?:st|nd|rd|th)) tab"
        r"(?= (?:in|on) (?:brave|chrome|edge|chromium)(?: browser)?$|$)", "", text,
    )
    text = re.sub(r"^(?:can you )?click,? (?=can you )", "", text)
    match = re.fullmatch(
        r"(?:(?:can|could|would) you )?(?:please )?(?:just )?"
        r"(?:go to|switch to|click(?: on)?|open(?: up)?|select|take me to) (?:the )?"
        r"(.+?)(?: (?:in|on) (?:brave|chrome|edge|chromium)(?: browser)?)?(?: please)?",
        text,
    )
    if not match:
        return ""
    phrase = match[1]
    name = re.sub(r" (?:(?:pinned|hidden) )?(?:tab|icon)$", "", phrase)
    if key(name) in {"mailshot", "pinnedmailshot", "hiddenmailshot"}:
        return "Mailshot"
    if key(name) in {"new", "anew", "another", "next", "previous", "last", "first", "current", "that", "this"}:
        return ""
    if phrase.endswith(" tab") and len(key(name)) >= 3:
        return name
    return ""


def spoken_browser(text, name):
    scope = re.search(r"\b(?:on|in) (brave|chrome|edge|chromium)\b", text, re.I)
    return scope[1].lower() if scope else ("brave" if key(name) == "mailshot" else "")


@dataclass(frozen=True)
class Tab:
    target: tuple[int, int]
    title: str
    point: tuple[int, int] | None
    selected: bool
    url: str = ""


_OBSERVED_TAB_URLS: dict[tuple[tuple[int, int], str], str] = {}

_TAB_STATUS_NOISE_RE = re.compile(
    r"(?:\s+-\s+(?:Pinned|Audio playing|Muted|(?:High\s+)?[Mm]emory usage\s+-\s+[\d.]+\s*[KMG]B))+\s*$",
    re.IGNORECASE,
)


def clean_tab_title(title: str) -> str:
    """Strip Chromium/Brave accessibility status suffixes (' - Pinned', ' - Memory usage - 164 MB') from AX tab labels."""
    raw = str(title or "").strip()
    if not raw:
        return ""
    cleaned = _TAB_STATUS_NOISE_RE.sub("", raw).strip()
    # Second pass in case suffixes appear in alternate order
    cleaned = _TAB_STATUS_NOISE_RE.sub("", cleaned).strip()
    return cleaned or raw


def canonical_browser_name(browser: str) -> str:
    """Map 'brave', 'Brave Browser', 'chrome', etc. to the canonical macOS application owner name."""
    k = key(browser or "")
    if not k:
        return ""
    for canonical, aliases in BROWSERS.items():
        if k == key(canonical) or k in aliases:
            return canonical
    return (browser or "").strip()


def _normalize_ax_url(raw_url: str) -> str:
    u = str(raw_url or "").strip()
    if not u or u == "None":
        return ""
    if "://" in u or u.startswith(("about:", "chrome:", "brave:", "edge:", "file:")):
        return u
    # Omnibox AXValue often omits https:// (e.g. 'mail.google.com/mail/u/0/#inbox' or '127.0.0.1:8765/settings')
    if u.startswith(("localhost", "127.0.0.1")) or ("." in u.split("/", 1)[0] and " " not in u):
        scheme = "http://" if u.startswith(("localhost", "127.0.0.1")) else "https://"
        return scheme + u
    return u


def read_window_active_url(ax, attr, window) -> str:
    """Read the active tab URL of a browser AXWindow via pure macOS Accessibility (zero AppleScript)."""
    doc = _normalize_ax_url(str(attr(window, "AXDocument") or ""))
    if doc:
        return doc
    # Fallback: scan shallow AXToolbar for 'Address and search bar' AXTextField or AXWebArea AXURL
    stack = [window]
    for _ in range(220):
        if not stack:
            break
        node = stack.pop()
        role = attr(node, "AXRole")
        if role == "AXTextField":
            desc = str(attr(node, "AXDescription") or attr(node, "AXTitle") or "").lower()
            if "address" in desc or "url" in desc or "location" in desc:
                val = _normalize_ax_url(str(attr(node, "AXValue") or ""))
                if val:
                    return val
            continue
        if role == "AXWebArea":
            wurl = _normalize_ax_url(str(attr(node, "AXURL") or ""))
            if wurl:
                return wurl
            continue
        if role == "AXMenu":
            continue
        stack.extend(attr(node, "AXChildren") or [])
    return ""


def _extract_domain_stems(query: str) -> list[str]:
    """Extract alphanumeric host stems from URL/domain queries (e.g. 'https://www.guitartricks.com/foo' -> ['guitartricks'])."""
    raw = (query or "").strip().lower()
    if "://" not in raw and not re.search(r"\b[a-z0-9-]+\.(?:com|org|net|io|ai|app|dev|co|za|edu|gov)\b", raw):
        return []
    no_scheme = raw.split("://", 1)[-1]
    host = no_scheme.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
    labels = [key(lbl) for lbl in host.split(".") if key(lbl)]
    ignore = {"www", "app", "mail", "com", "org", "net", "io", "ai", "dev", "co", "za", "uk", "us", "edu", "gov"}
    stems = [lbl for lbl in labels if lbl not in ignore and len(lbl) >= 3]
    if not stems and labels:
        stems = [labels[0]]
    return stems


def _adjacent_word_compounds(title_word_seq: list[str]) -> set[str]:
    """Return exact whole words plus concatenations of 2..3 adjacent whole words (never mid-word prefixes)."""
    compounds = set(title_word_seq)
    n = len(title_word_seq)
    for i in range(n):
        if i + 1 < n:
            compounds.add(title_word_seq[i] + title_word_seq[i + 1])
        if i + 2 < n:
            compounds.add(title_word_seq[i] + title_word_seq[i + 1] + title_word_seq[i + 2])
    return compounds


def _matches_truncated_multiword_prefix(query_words: list[str], title_word_seq: list[str]) -> bool:
    """Match visually truncated multi-word tab labels (e.g. 'pro sil' -> 'Pro Silva Cowbell').

    Requires >= 2 query tokens where the first N-1 tokens match exact consecutive whole words
    and the final token (len >= 3) prefixes the immediately following whole word. Single-word
    queries NEVER prefix-match so 'Mailshot' never matches 'Mailshotter'.
    """
    if len(query_words) < 2 or len(query_words[-1]) < 3:
        return False
    m = len(query_words)
    if len(title_word_seq) < m:
        return False
    head = query_words[:-1]
    tail = query_words[-1]
    for start in range(0, len(title_word_seq) - m + 1):
        if title_word_seq[start : start + m - 1] == head and title_word_seq[start + m - 1].startswith(tail):
            return True
    return False


_TAB_ORDINALS: dict[str, int] = {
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

_TAB_QUERY_NOISE_WORDS: frozenset[str] = frozenset({
    "tab", "tabs", "pinned", "active", "selected", "current", "the", "a", "an",
    "from", "left", "right", "in", "on", "of", "at", "browser",
    "brave", "bravebrowser", "chrome", "googlechrome", "chromium", "edge", "microsoftedge",
})


def _extract_tab_query_and_ordinal(raw_query: str) -> tuple[str, int | None]:
    """Strip conversational/chrome qualifiers (e.g. 'Mailshot tab (third from left)') into (clean_title, ordinal)."""
    raw = (raw_query or "").strip()
    if not raw:
        return "", None
    # Strip parenthetical positional hints such as "(third from left)" while extracting any ordinal inside
    ordinal: int | None = None
    tokens = [w for w in re.split(r"[^a-zA-Z0-9]+", raw) if w]
    kept: list[str] = []
    from_right = any(key(t) == "right" for t in tokens) and not any(key(t) == "left" for t in tokens)
    for tok in tokens:
        k = key(tok)
        if not k:
            continue
        if ordinal is None and k in _TAB_ORDINALS:
            ord_v = _TAB_ORDINALS[k]
            ordinal = (-ord_v if (from_right and ord_v > 0) else ord_v)
            continue
        if k in _TAB_QUERY_NOISE_WORDS:
            continue
        kept.append(tok)
    cleaned = " ".join(kept).strip()
    return cleaned, ordinal


def _sort_tabs_left_to_right(tabs):
    """Order tabs per window left-to-right by their tab-strip (x, y) point when available."""
    return sorted(
        list(tabs),
        key=lambda t: (
            t.target[0] if isinstance(t.target, tuple) else 0,
            t.target[1] if isinstance(t.target, tuple) and len(t.target) > 1 else 0,
            t.point[0] if t.point is not None else 999999,
            t.point[1] if t.point is not None else 999999,
        ),
    )


def resolve_with_candidates(tabs, query, *, expect_unique: bool = True):
    ordered_tabs = _sort_tabs_left_to_right(tabs)
    raw_stripped = (query or "").strip()
    is_url_like = ("://" in raw_stripped) or bool(
        re.search(r"(?:\b[a-z0-9-]+\.(?:com|org|net|io|ai|app|dev|co|za)\b|localhost:\d+|127\.0\.0\.1)", raw_stripped, re.I)
    )
    cleaned_query, ordinal = _extract_tab_query_and_ordinal(query)
    eff_query = raw_stripped if is_url_like else (cleaned_query if len(key(cleaned_query)) >= 3 else query)
    wanted = key(eff_query)

    # Pure ordinal query (e.g. "third tab from left") with no title tokens
    if not cleaned_query and not is_url_like and ordinal is not None and ordered_tabs:
        idx = (len(ordered_tabs) + ordinal) if ordinal < 0 else (ordinal - 1)
        if 0 <= idx < len(ordered_tabs):
            chosen = ordered_tabs[idx]
            return chosen, "", [chosen]
        return None, "tab_not_found", []

    if len(wanted) < 3:
        return None, "name_too_short", []

    matches = []
    q_sub_low = raw_stripped.casefold()
    domain_stems = _extract_domain_stems(raw_stripped) if is_url_like else []

    # 1) Direct URL substring match when tab.url is populated
    for tab in ordered_tabs:
        t_url = str(getattr(tab, "url", "") or "").strip()
        if t_url and q_sub_low and q_sub_low in t_url.casefold():
            matches.append(tab)

    # 2) Exact clean title or title segment match
    for tab in ordered_tabs:
        if tab in matches:
            continue
        ctitle = clean_tab_title(tab.title)
        parts = re.split(r"\s+[-|\u2013\u2014]\s+|\s*•\s*", ctitle)
        if any(key(re.sub(r"^\(\d+\)\s*", "", part)) == wanted for part in [ctitle, *parts]):
            matches.append(tab)

    # 3) Whole-word / adjacent-compound / truncated-multiword / domain-stem match on clean title
    if not matches:
        words = (
            domain_stems
            if domain_stems
            else [key(w) for w in re.split(r"[^a-zA-Z0-9]+", eff_query.strip()) if len(key(w)) >= 2]
        )
        if words:
            fuzzy = []
            for tab in ordered_tabs:
                ctitle = clean_tab_title(tab.title)
                t_url = str(getattr(tab, "url", "") or "").casefold()
                seq = [key(w) for w in re.split(r"[^a-zA-Z0-9]+", ctitle) if key(w)]
                title_compounds = _adjacent_word_compounds(seq)
                if (
                    all(w in title_compounds for w in words)
                    or _matches_truncated_multiword_prefix(words, seq)
                    or (t_url and all(w in key(t_url) for w in words))
                ):
                    fuzzy.append(tab)
            if fuzzy:
                matches = fuzzy

    # 4) Phonetic / edit-distance fallback for STT mishearings (e.g. "Mailspring" -> "Mailshot")
    # Explicitly excludes strict substring extensions (e.g. "Mailshot" must NOT match "Mailshotter").
    if not matches:
        from difflib import SequenceMatcher

        q_key = key(eff_query)
        if len(q_key) >= 4:
            scored_tabs: list[tuple[float, Any]] = []
            for tab in ordered_tabs:
                ctitle = clean_tab_title(tab.title)
                t_tokens = [key(w) for w in re.split(r"[^a-zA-Z0-9]+", ctitle) if len(key(w)) >= 4]
                t_url = str(getattr(tab, "url", "") or "").casefold()
                if t_url:
                    t_tokens.extend(key(w) for w in re.split(r"[^a-zA-Z0-9]+", t_url) if len(key(w)) >= 4)
                best_ratio = 0.0
                for tok in t_tokens:
                    if tok == q_key or tok.startswith(q_key) or q_key.startswith(tok):
                        continue
                    if tok[:4] == q_key[:4]:
                        r = SequenceMatcher(None, q_key, tok).ratio()
                        if r > best_ratio:
                            best_ratio = r
                if best_ratio >= 0.54:
                    scored_tabs.append((best_ratio, tab))
            if scored_tabs:
                scored_tabs.sort(key=lambda pair: pair[0], reverse=True)
                top_score = scored_tabs[0][0]
                matches = [t for sc, t in scored_tabs if (top_score - sc) <= 0.05]

    if len(matches) == 1:
        return matches[0], "", matches

    if len(matches) > 1 and ordinal is not None:
        # Disambiguate duplicate matching tabs ONLY when caller explicitly supplied a positional ordinal
        idx_all = (len(ordered_tabs) + ordinal) if ordinal < 0 else (ordinal - 1)
        if 0 <= idx_all < len(ordered_tabs) and ordered_tabs[idx_all] in matches:
            return ordered_tabs[idx_all], "", [ordered_tabs[idx_all]]
        idx_m = (len(matches) + ordinal) if ordinal < 0 else (ordinal - 1)
        if 0 <= idx_m < len(matches):
            return matches[idx_m], "", [matches[idx_m]]

    if len(matches) > 1 and not expect_unique:
        return matches[0], "", matches

    if len(matches) != 1:
        return None, ("ambiguous_tab" if matches else "tab_not_found"), matches
    return matches[0], "", matches


def resolve(tabs, query):
    tab, err, _ = resolve_with_candidates(tabs, query)
    return tab, err


def _tab_nodes(attr, root):
    stack = [root]
    # Chromium's tab strip is outside AXWebArea. Never search page buttons or links.
    for _ in range(1000):
        if not stack:
            return
        node = stack.pop()
        role = attr(node, "AXRole")
        if role in ("AXWebArea", "AXMenu", "AXToolbar"):
            continue
        if role == "AXTab" or (role == "AXRadioButton" and attr(node, "AXSubrole") == "AXTabButton"):
            yield node
            continue
        stack.extend(attr(node, "AXChildren") or [])
    raise RuntimeError("Browser UI search incomplete")


def read_tabs(control, browser=""):
    bg = control.bg
    if not bg or not bg.available():
        return []
    ax, attr = bg._ax, bg._attr
    windows = dict(control.windows())
    pids = {pid for (pid, _), owner in windows.items()
            if owner in BROWSERS and (not browser or key(browser) in BROWSERS[owner])}
    tabs = []
    for pid in pids:
        app = ax.AXUIElementCreateApplication(pid)
        for window in attr(app, "AXWindows") or []:
            target = next((t for t in windows if t[0] == pid and control._matches(window, t[1])), None)
            if not target:
                continue
            win_active_url = read_window_active_url(ax, attr, window)
            for node in _tab_nodes(attr, window):
                title = str(attr(node, "AXTitle") or attr(node, "AXDescription") or "")
                pos, size = attr(node, "AXPosition"), attr(node, "AXSize")
                point = None
                if pos and size:
                    ok, xy = ax.AXValueGetValue(pos, ax.kAXValueCGPointType, None)
                    valid, wh = ax.AXValueGetValue(size, ax.kAXValueCGSizeType, None)
                    if ok and valid and wh.width >= 12 and wh.height >= 10:
                        # Stay clear of the close button on the right.
                        point = (int(xy.x + min(wh.width / 2, 35)), int(xy.y + wh.height / 2))
                selected = attr(node, "AXSelected")
                if selected is None:
                    selected = attr(node, "AXValue")
                is_sel = selected in (True, 1, "1")
                ctitle = clean_tab_title(title)
                node_url = _normalize_ax_url(str(attr(node, "AXURL") or ""))
                if is_sel and win_active_url:
                    tab_url = win_active_url
                    if ctitle:
                        _OBSERVED_TAB_URLS[(target, ctitle)] = win_active_url
                elif node_url:
                    tab_url = node_url
                else:
                    tab_url = _OBSERVED_TAB_URLS.get((target, ctitle), "")
                tabs.append(Tab(target, title, point, is_sel, tab_url))
    return _sort_tabs_left_to_right(tabs)


def raise_browser_window(control, window_target: tuple[int, int]) -> bool:
    """Bring a specific browser window (pid, wid) to the front via pure Accessibility + AppKit."""
    if control is None or not isinstance(window_target, tuple) or len(window_target) < 2:
        return False
    pid, wid = int(window_target[0]), int(window_target[1])
    raised = False
    try:
        import AppKit  # type: ignore

        app_inst = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app_inst is not None:
            opts = getattr(AppKit, "NSApplicationActivateIgnoringOtherApps", 1 << 1)
            if app_inst.activateWithOptions_(opts):
                raised = True
    except Exception:
        pass
    bg = getattr(control, "bg", None)
    ax = getattr(bg, "_ax", None)
    attr = getattr(bg, "_attr", None)
    if ax is not None and attr is not None:
        try:
            app_el = ax.AXUIElementCreateApplication(pid)
            try:
                if ax.AXUIElementSetAttributeValue(app_el, "AXFrontmost", True) == 0:
                    raised = True
            except Exception:
                pass
            for win in attr(app_el, "AXWindows") or ():
                if hasattr(control, "_matches") and control._matches(win, wid):
                    try:
                        ax.AXUIElementSetAttributeValue(win, "AXMain", True)
                    except Exception:
                        pass
                    try:
                        ax.AXUIElementPerformAction(win, "AXRaise")
                        raised = True
                    except Exception:
                        pass
                    break
        except Exception:
            pass
    return raised


def read_active_tab_state(control, window_target: tuple[int, int] | None = None, browser: str = "") -> dict:
    """Read back the active tab's title and URL via pure macOS Accessibility (zero AppleScript)."""
    tabs = read_tabs(control, browser)
    selected_tabs = [
        t for t in tabs
        if t.selected and (window_target is None or t.target == window_target)
    ]
    if not selected_tabs and tabs:
        selected_tabs = [t for t in tabs if t.selected]
    active = selected_tabs[0] if selected_tabs else None
    win_url = str(getattr(active, "url", "") or "")
    bg = getattr(control, "bg", None)
    ax = getattr(bg, "_ax", None)
    attr = getattr(bg, "_attr", None)
    eff_target = active.target if active is not None else window_target
    if not win_url and ax is not None and attr is not None and eff_target is not None:
        try:
            app_el = ax.AXUIElementCreateApplication(int(eff_target[0]))
            for win in attr(app_el, "AXWindows") or ():
                if hasattr(control, "_matches") and control._matches(win, int(eff_target[1])):
                    win_url = read_window_active_url(ax, attr, win)
                    break
        except Exception:
            pass
    if active is not None and win_url:
        ct = clean_tab_title(active.title)
        if ct:
            _OBSERVED_TAB_URLS[(active.target, ct)] = win_url
    return {
        "title": active.title if active is not None else "",
        "clean_title": clean_tab_title(active.title) if active is not None else "",
        "url": win_url,
        "selected": bool(active.selected) if active is not None else False,
        "window_target": list(eff_target) if eff_target is not None else None,
    }


def describe_tabs_for_tree(control, browser="") -> list[dict]:
    """Return left-to-right indexed browser tab metadata for tree-first checks and refusal hints."""
    if control is None:
        return []
    raw_tabs = read_tabs(control, browser)
    per_win_idx: dict[tuple[int, int], int] = {}
    out: list[dict] = []
    for t in raw_tabs:
        per_win_idx[t.target] = per_win_idx.get(t.target, 0) + 1
        out.append(
            {
                "index_from_left": per_win_idx[t.target],
                "title": t.title,
                "clean_title": clean_tab_title(t.title),
                "url": str(getattr(t, "url", "") or ""),
                "selected": bool(t.selected),
                "point": list(t.point) if t.point is not None else None,
                "window_target": list(t.target),
            }
        )
    return out


class TabRequest:
    """Keep the original window and title pinned across consent and verification."""

    def __init__(self, control, name, browser="", *, expect_unique: bool = True):
        self.control = control
        self.name = name
        self.browser = browser
        self.expect_unique = bool(expect_unique)
        self.original = None
        self.active = None
        self.candidates = []
        self.available_tabs = []
        self.matched_count = 0

    def lookup(self):
        tabs = read_tabs(self.control, self.browser)
        self.available_tabs = [t.title for t in tabs if str(t.title or "").strip()]
        tab, error, cands = resolve_with_candidates(tabs, self.name, expect_unique=self.expect_unique)
        self.candidates = list(cands)
        self.matched_count = len(cands)
        if not tab:
            return None, error
        if self.original and (tab.target, tab.title) != (self.original.target, self.original.title):
            return None, "tab_changed"
        selected = [(t.title, t.point) for t in tabs if t.target == tab.target and t.selected]
        if not self.original:
            self.original = tab
            self.active = selected
        elif not tab.selected and selected != self.active:
            return None, "active_tab_changed"
        return tab, ""

    def press(self, approved, *, raise_window: bool = False):
        tab, error = self.lookup()
        if not tab:
            return False, error
        if raise_window:
            raise_browser_window(self.control, tab.target)
        if tab.selected:
            return True, ""
        if not tab.point or tab.point != self.original.point:
            return False, "tab_moved"
        bg = self.control.bg
        hit = bg.window_at(*tab.point)
        if not hit or hit[:2] != tab.target:
            return False, "tab_obscured"
        if not approved and not self.control.safe():
            return False, "window_became_active"
        # Address only the browser process, even when foreground access was approved.
        bg.bound_window = tab.target
        result = bg.click(*tab.point, "click")
        return (True, "") if result.get("ok") else (False, "tab_input_failed")
