"""4-Tier Computer-Use Safety Gate with fast-path AX bypass and Unicode anti-spoofing.

Adapted from Freefall's `safety/gate.py` (MIT):
1. Mode gate: `guide` refuses all acting commands; `background` refuses OS-global shortcuts.
2. Tier 1 (Hard Deny): Dangerous shell/terminal commands (`curl ... | sh`, `sudo`,
   `rm -rf`, `mkfs`, `dd if=`, disabling checks) and password/secure fields.
3. Tier 2 (Always Confirm): File-delete chords, app quit / window or tab close chords
   (which still ask even when general confirmations are turned off), send chords,
   and `type` commands containing embedded line breaks (`\\n`, `\\r`, Unicode breaks).
4. Fast Path (`fast_path=True`): Sub-millisecond local approval for `el_press` (focus)
   or single-line plain `el_type` on verified non-dialog, non-password `AXTextField` /
   `AXSearchField` elements whose labels carry zero risk/credential/payment/digit stems.
5. Tier 3 & 4 (Decider Risk Check + Unicode `Cf`-Stripped AX Name Floor): Queries
   `Decider` with timeout (falling back to `LocalDecider` on timeout, and failing
   closed to `confirm` on `MalformedDecision`), floored by spoof-resistant AX target
   and dialog button checks (`"Se\\u200bnd"` -> `"Send"` -> `confirm`).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
from typing import Any, Literal, Mapping, Sequence
import unicodedata

from distr.core.decide.base import Decider, MalformedDecision, risk
from distr.core.decide.local import (
    DECLARED_COST_EFFECTS,
    LocalDecider,
    backs_out_text,
    classify_action_cost,
    has_risky_text,
    normalize_visible_text,
    strip_unicode_format_chars,
)
from distr.core.instant_commands import resolve_platform

from .commands import (
    GLOBAL_COMBOS,
    GUIDE_VERBS,
    MUTATING_VERBS,
    Command,
    ExecutionMode,
)

LINE_BREAKS: frozenset[str] = frozenset("\n\r\x03\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")

_SHELL = r"(?:(?:ba|z|da|k|a|c|tc|mk|ya)?sh|fish)\b"
_FETCH = r"\b(?:curl|wget)\b"
_INTERP = r"(?:python[0-9.]*|perl[0-9.]*|ruby|node(?:js)?|php[0-9.]*|osascript)\b"
_PS = r"(?:pwsh|powershell)(?:\.exe)?\b"
_STDIN = r"(?:-|/dev/stdin|/dev/fd/0|/proc/self/fd/0)(?=\s|$|[;&|)])"
_END = r"(?=\s*+(?:[;&|)#\r\n]|[0-9]*+>(?!=)|$))"
_STDIN_INTERP = (
    rf"{_INTERP}(?:\s++(?:-(?![a-z0-9]*[cemrp])[a-z0-9]++|--(?!eval|print|command)[\w-]++))*+"
    rf"(?:(?:\s++--)?\s++{_STDIN}|{_END})"
    rf"|{_PS}(?:\s++-(?!(?:c|command|commandwithargs|cwa|e|ec|encodedcommand|f|file)\b)\w++"
    r"(?:\s++(?!-)[^\s;&|()<>]++)?)*+"
    rf"(?:\s++(?:-(?:c|command|f|file)\s++)?{_STDIN}|{_END})"
)
_WRAP = (
    r"(?:env|command|exec|nohup|xargs|busybox|nice|setsid|time|stdbuf|timeout|sudo|doas|"
    r"caffeinate|unbuffer|arch|ionice|chrt|flock)"
)
_PIPE = r"(?<!\|)(?<!\|\s)\|(?!\|)&?"
_PATH = r"[^\s|;&()<>`]*/"
_TARGET = (
    r"(?:[({]\s*+)*+"
    rf"(?:(?:(?:{_PATH})?{_WRAP}\b[^|;&()\r\n]*?\s)?"
    rf"(?:(?:{_PATH})?{_SHELL}|[\"']?\$\{{?SHELL\b"
    r"|(?:source|\.)\s++(?:/dev/stdin|/dev/fd/0|/proc/self/fd/0|-)(?=\s|$|[;&|)])"
    rf"|\"[^\"\r\n]*/{_SHELL}\"|'[^'\r\n]*/{_SHELL}'"
    rf"|(?:`|\$\()[^`)|;&\r\n]*?\b{_SHELL})"
    rf"|(?:(?:{_PATH})?{_WRAP}\b(?:\s++(?:-[^\s]++|[0-9.]++|(?!-)[^\s/|;&()]*+/[^\s]*+))*\s++)?"
    rf"(?:{_PATH})?[\w.-]*+(?:[?*]|\[[^\]\s/]++\])[\w.?*\[\]-]*+(?=\s|$|[;&|)]))"
)
_INTERP_TARGET = (
    r"(?:[({]\s*+)*+"
    rf"(?:(?:{_PATH})?{_WRAP}\b[^|;&()\r\n]*?\s)?(?:{_PATH})?(?:{_STDIN_INTERP})"
)
_OPEN = r"(?:\$\(|<\(|(?<![\w\]])=\(|`)"
_STARTER = rf"(?:\b{_SHELL}|\beval\b|\bsource\b|(?:^|(?<=[\s;&|(]))\.(?=\s))"
_INTERP_RUNS = rf"(?<!-)\b(?:{_INTERP}|{_PS})(?:\s++-[\w-]++)*+(?:\s++-(?=\s))?(?:\s*+(?:<<<|<)\s*+|\s++)[\"']?{_OPEN}[^)`]*?{_FETCH}"
_BETWEEN = rf"(?:(?!{_OPEN}|{_STARTER})[^;&|\r\n]|(?:\$\(|<\(|(?<![\w\]])=\()[^)]*+\)|`[^`]*+`)*?"
_REMOTE_SCRIPT = (
    rf"{_FETCH}(?:(?!{_FETCH})[^\r\n])*?(?:{_PIPE}|>\()\s*+{_TARGET}"
    rf"|{_STARTER}{_BETWEEN}{_OPEN}[^)`]*?{_FETCH}"
    rf"|{_FETCH}\s++[^|\s](?:(?!{_FETCH})[^\r\n])*?(?:{_PIPE}|>\()\s*+{_INTERP_TARGET}"
    rf"|{_INTERP_RUNS}"
)

DENY_TEXT_RE = re.compile(
    r"(rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r|\bsudo\b|\bmkfs\b|\bdd\s+if=|:\(\)\s*\{|"
    rf"{_REMOTE_SCRIPT}|\bdiskutil\s+erase|\bcsrutil\s+disable|--no-confirm\b|--confirmations[=\s]+off\b)",
    re.I | re.M,
)

_CARET_ESCAPE_RE = re.compile(r"\^(?=[^\r\n])")
_CONTINUATION_JOIN_RE = re.compile(r"(?:\\|\^)\r?\n")
_CMD_VAR_SLICE_RE = re.compile(r"%[A-Za-z_][A-Za-z0-9_]*:~[0-9,\-]+%")
_ANSI_C_QUOTE_RE = re.compile(r"\$'((?:[^'\\]|\\.)*)'")

WINDOWS_DENY_TEXT_RE = re.compile(
    r"(?:\bformat(?:\.com|\.exe)?\s+[a-z]:|\bvssadmin(?:\.exe)?\s+delete\b|\breg(?:\.exe)?\s+(?:delete|import|restore)\b|"
    r"%comspec%|"
    r"\b(?:powershell|pwsh)(?:\.exe)?\s+(?:-\w+\s+)*[-/–—―]e(?:c|n(?:c(?:o(?:d(?:ed?\w*)?)?)?)?)?(?=[\s'\",:])|"
    r"\b(?:invoke-expression|iex)\s*\(|\b(?:invoke-expression|iex)(?=\s)|\[scriptblock\]::create\s*\(|"
    r"\b(?:set|add)-mppreference\b[^;&|\r\n]*?\s[-–—―](?:exclusion\w*|d(?!e[bf])\w*(?!(?::|\s+)['\"]?(?:\$false|false|0)['\"]?(?=[\s;&|)]|$)))|"
    r"(?:\bcmd(?:\.exe)?\s*/[a-z]\s+|\$env:\w+[\\/])\s*(?:del|erase|rd|rmdir|diskpart|shutdown|taskkill|bcdedit|remove-item)\b)",
    re.I,
)

# Close / quit combos always ask even if user set `confirmations=False`
CLOSE_COMBOS: dict[str, list[set[str]]] = {
    "macos": [{"cmd", "q"}, {"cmd", "w"}, {"cmd", "option", "w"}, {"cmd", "option", "escape"}],
    "windows": [{"option", "f4"}, {"control", "w"}, {"control", "f4"}],
    "linux": [{"option", "f4"}, {"control", "w"}, {"control", "q"}],
}

ALWAYS_CONFIRM_COMBOS: dict[str, list[set[str]]] = {
    "macos": [
        {"cmd", "delete"},
        {"cmd", "option", "delete"},
        {"cmd", "shift", "delete"},
        {"cmd", "return"},
        {"cmd", "shift", "d"},
    ],
    "windows": [
        {"shift", "forwarddelete"},
        {"shift", "delete"},
        {"control", "return"},
        {"cmd", "r"},
        {"cmd", "l"},
    ],
    "linux": [
        {"shift", "forwarddelete"},
        {"shift", "delete"},
        {"control", "return"},
    ],
}

SAFE_FAST_FIELD_ROLES: frozenset[str] = frozenset(
    {"axtextfield", "axsearchfield", "textfield", "text field", "searchfield", "search field"}
)
PASSWORD_ROLES: frozenset[str] = frozenset(
    {"axsecuretextfield", "securetextfield", "password", "passwordfield", "password field"}
)
FAST_PATH_BLOCK_STEMS = re.compile(
    r"\b(password|passcode|pin|secret|token|key|card|cvv|cvc|iban|routing|account|ssn|id|otp|2fa|"
    r"terminal|shell|console|command|pay|amount|price|email|recipient|to)\b|\d",
    re.I,
)


def contains_line_break(text: str) -> bool:
    return any(ch in LINE_BREAKS for ch in (text or ""))


def _decode_ansi_c_quotes(text: str) -> str:
    """Decode bash/zsh $'...' strings and cut at NUL (Freefall 0.3.0 gate hardening)."""
    if "$'" not in text:
        return text

    def _repl(match: re.Match[str]) -> str:
        raw = match.group(1)
        out: list[str] = []
        i = 0
        while i < len(raw):
            ch = raw[i]
            if ch == "\\" and i + 1 < len(raw):
                nxt = raw[i + 1]
                if nxt == "x" and i + 3 < len(raw):
                    try:
                        val = int(raw[i + 2 : i + 4], 16)
                        if val == 0:
                            break
                        out.append(chr(val))
                        i += 4
                        continue
                    except ValueError:
                        pass
                elif nxt == "0":
                    break
                elif nxt == "n":
                    out.append("\n")
                elif nxt == "r":
                    out.append("\r")
                elif nxt == "t":
                    out.append("\t")
                else:
                    out.append(nxt)
                i += 2
            else:
                out.append(ch)
                i += 1
        return "".join(out)

    return _ANSI_C_QUOTE_RE.sub(_repl, text)


def contains_hard_deny_text(text: str, *, platform: str | None = None) -> str | None:
    if not text:
        return None
    cleaned = strip_unicode_format_chars(text)
    decoded = _decode_ansi_c_quotes(cleaned)
    joined = _CONTINUATION_JOIN_RE.sub("", decoded)
    caret_free = _CARET_ESCAPE_RE.sub("", joined) if "^" in joined else joined
    is_win = resolve_platform(platform) == "windows"
    for variant in dict.fromkeys((cleaned, decoded, joined, caret_free)):
        if DENY_TEXT_RE.search(variant):
            return "hard_deny_dangerous_command_text"
        if is_win and (WINDOWS_DENY_TEXT_RE.search(variant) or _CMD_VAR_SLICE_RE.search(variant)):
            return "hard_deny_windows_destructive_command"
    return None


@dataclass(frozen=True)
class GateVerdict:
    decision: Literal["allow", "confirm", "deny"]
    reason: str
    fast_path: bool = False
    risk_score: float = 0.0
    would_ask_in_dry_run: bool = False

    @property
    def allowed_immediately(self) -> bool:
        return self.decision == "allow"


def _element_all_labels(element: Mapping[str, Any] | None) -> list[str]:
    if not element:
        return []
    out: list[str] = []
    for key in ("title", "label", "name", "placeholder", "id", "help", "ancestor"):
        val = element.get(key)
        if isinstance(val, str) and val.strip():
            out.append(strip_unicode_format_chars(val.strip()))
    return out


def _is_password_element(element: Mapping[str, Any] | None) -> bool:
    if not element:
        return False
    role = normalize_visible_text(str(element.get("role") or ""))
    if role in PASSWORD_ROLES or "secure" in role or "password" in role:
        return True
    for label in _element_all_labels(element):
        norm = normalize_visible_text(label)
        if any(word in norm for word in ("password", "passcode", "passphrase", "mot de passe", "contraseña", "passwort")):
            return True
    return False


def _fast_path_eligible(
    cmd: Command,
    element: Mapping[str, Any] | None,
    *,
    held_modifiers: bool,
) -> bool:
    if held_modifiers or element is None:
        return False
    if cmd.verb not in ("el_press", "el_type"):
        return False
    if element.get("enabled") is False:
        return False
    if element.get("dialog") or element.get("layer") == "dialog":
        return False
    if _is_password_element(element):
        return False
    role = normalize_visible_text(str(element.get("role") or ""))
    if role not in SAFE_FAST_FIELD_ROLES:
        return False
    labels = _element_all_labels(element)
    if not labels:
        return False
    for lbl in labels:
        if has_risky_text(lbl) or FAST_PATH_BLOCK_STEMS.search(normalize_visible_text(lbl)):
            return False
    if cmd.verb == "el_type":
        typed = str(cmd.args.get("text") or "")
        if not typed or contains_line_break(typed):
            return False
        if any(not ch.isprintable() or unicodedata.category(ch) == "Cf" for ch in typed):
            return False
        if contains_hard_deny_text(typed):
            return False
    return True


def _target_floor_requires_confirm(target_element: Mapping[str, Any] | None) -> str | None:
    """Tier 4 floor: target button/element or enclosing dialog carries risky text."""
    if not target_element:
        return None
    primary_labels = [
        strip_unicode_format_chars(str(target_element.get(k) or ""))
        for k in ("title", "label", "name")
        if target_element.get(k)
    ]
    all_labels = _element_all_labels(target_element)
    for lbl in all_labels:
        if has_risky_text(lbl):
            return f"target_element_risky_label:{lbl[:48]}"

    dialog_text = strip_unicode_format_chars(str(target_element.get("dialog") or ""))
    if dialog_text and has_risky_text(dialog_text):
        # A dialog button inside a risky confirmation sheet asks unless it clearly backs out (e.g. Cancel)
        if primary_labels and all(backs_out_text(lbl) for lbl in primary_labels):
            return None
        return "enclosing_dialog_risky_prompt"
    return None


_RETURN_CONFIRM_ROLES: frozenset[str] = frozenset(
    {"axtextarea", "textarea", "text area", "textbox", "text box", "document"}
)
_RETURN_CONFIRM_CHAT_RE = re.compile(
    r"\b(message|chat|reply|comment|post|compose|composer|whatsapp|telegram|slack|discord|terminal|shell)\b",
    re.I,
)


def _return_in_chat_or_text_field(element: Mapping[str, Any] | None) -> bool:
    """Return True when pressing bare Return on `element` could send a message or run a command."""
    if not element:
        return False
    role = normalize_visible_text(str(element.get("role") or ""))
    if role in ("axsearchfield", "searchfield", "search field"):
        return False
    if role in _RETURN_CONFIRM_ROLES:
        return True
    if role in SAFE_FAST_FIELD_ROLES:
        return any(_RETURN_CONFIRM_CHAT_RE.search(lbl) for lbl in _element_all_labels(element))
    return False


class SafetyGate:
    """4-Tier computer-use safety gate shared by Oracle, Chat tools, and Workflow computer-use."""

    def __init__(
        self,
        *,
        decider: Decider | None = None,
        mode: ExecutionMode = "background",
        platform: str | None = None,
        confirmations: bool = True,
        fast_path: bool = True,
        decider_timeout_s: float = 1.5,
        risk_threshold: float = 2.0,
    ) -> None:
        self._local = LocalDecider()
        self.decider: Decider = decider or self._local
        self.mode: ExecutionMode = mode
        self.platform: str = resolve_platform(platform)
        self.confirmations: bool = confirmations
        self.fast_path: bool = fast_path
        self.decider_timeout_s: float = decider_timeout_s
        self.risk_threshold: float = risk_threshold

    async def evaluate(
        self,
        cmd: Command,
        *,
        target_element: Mapping[str, Any] | None = None,
        focused_element: Mapping[str, Any] | None = None,
        frames: Sequence[bytes] = (),
        held_modifiers: bool = False,
        declared_effect: str | None = None,
    ) -> GateVerdict:
        # 0. Mode gate
        if self.mode == "guide" and cmd.verb not in GUIDE_VERBS:
            return GateVerdict("deny", "guide_mode_read_only")

        if cmd.verb not in MUTATING_VERBS:
            return GateVerdict("allow", "non_mutating_command")

        effective_target = target_element
        if effective_target is None and cmd.verb == "press":
            keys_set = set(cmd.args.get("keys") or ())
            if keys_set in ({"return"}, {"space"}):
                effective_target = focused_element
        if effective_target is None and cmd.verb == "type":
            effective_target = focused_element

        # 1. Hard Deny rules (never overridden by confirmations=False or dry-run)
        if _is_password_element(effective_target):
            return GateVerdict("deny", "password_or_secure_field_blocked")

        if cmd.verb in ("type", "el_type", "open"):
            text_val = str(cmd.args.get("text") or "")
            if deny_reason := contains_hard_deny_text(text_val, platform=self.platform):
                return GateVerdict("deny", deny_reason)

        if cmd.verb == "press":
            keys_set = set(cmd.args.get("keys") or ())
            if self.mode == "background" and keys_set in GLOBAL_COMBOS.get(self.platform, []):
                return GateVerdict("deny", "background_mode_blocks_global_shortcut")

        # 2. Always-Confirm rules
        if cmd.verb == "press":
            keys_set = set(cmd.args.get("keys") or ())
            if keys_set in CLOSE_COMBOS.get(self.platform, []):
                # Quit/close STILL asks even when confirmations=False
                return self._finalize_confirm("close_or_quit_shortcut", force_even_without_confirmations=True)
            if keys_set in ALWAYS_CONFIRM_COMBOS.get(self.platform, []):
                return self._finalize_confirm("always_confirm_destructive_or_send_shortcut")
            if keys_set in ({"return"}, {"enter"}) and _return_in_chat_or_text_field(effective_target):
                return self._finalize_confirm("return_in_focused_chat_or_text_field")

        if cmd.verb in ("type", "el_type"):
            text_val = str(cmd.args.get("text") or "")
            if contains_line_break(text_val):
                return self._finalize_confirm("multiline_typed_text_presses_return")

        # 3. Fast Path for verified safe AX text/search fields
        if self.fast_path and _fast_path_eligible(cmd, effective_target, held_modifiers=held_modifiers):
            return GateVerdict("allow", "fast_path_safe_named_textfield", fast_path=True)

        # 4. Tier 4 AX Target / Dialog Name Floor (checked deterministically)
        floor_reason = _target_floor_requires_confirm(effective_target)

        # Monotonic cost floor (Opensky `controls/cost.js` invariant):
        # Local facts come first; a model-declared effect can only ADD confirmation, never remove one.
        norm_effect = str(declared_effect or "").strip().lower()
        if norm_effect in DECLARED_COST_EFFECTS and floor_reason is None:
            floor_reason = f"declared_effect:{norm_effect}"
        if floor_reason is None and effective_target is not None:
            local_cost = classify_action_cost(" ".join(_element_all_labels(effective_target)))
            if local_cost is not None:
                floor_reason = f"local_cost_category:{local_cost}"

        # 5. Tier 3 Decider Risk Score (with offline timeout fallback & fail-closed MalformedDecision)
        action_desc = cmd.raw or f"{cmd.verb} {cmd.args}"
        target_summary = " ".join(_element_all_labels(effective_target))
        dialog_summary = strip_unicode_format_chars(str((effective_target or {}).get("dialog") or ""))
        state = {"target_text": target_summary, "dialog_text": dialog_summary, "mode": self.mode}

        try:
            answers = await asyncio.wait_for(
                self.decider.decide([risk(5)], text=action_desc, images=frames, state=state),
                timeout=self.decider_timeout_s,
            )
            score = float(answers[0].score or 0.0) if answers else 0.0
        except MalformedDecision:
            # Fail closed when a remote backend answers with malformed data
            return self._finalize_confirm("malformed_decision_fail_closed", risk_score=4.0)
        except Exception:
            # Network timeout or unreachable remote decider falls back to LocalDecider
            fallback_answers = await self._local.decide([risk(5)], text=action_desc, state=state)
            score = float(fallback_answers[0].score or 0.0) if fallback_answers else 0.0

        if floor_reason is not None:
            return self._finalize_confirm(floor_reason, risk_score=score)
        if score >= self.risk_threshold:
            return self._finalize_confirm(f"high_risk_score:{score:.1f}", risk_score=score)

        return GateVerdict("allow", "ok", risk_score=score)

    def _finalize_confirm(
        self,
        reason: str,
        *,
        risk_score: float = 4.0,
        force_even_without_confirmations: bool = False,
    ) -> GateVerdict:
        if not self.confirmations and not force_even_without_confirmations:
            return GateVerdict("allow", f"confirmations_disabled:{reason}", risk_score=risk_score)
        if self.mode == "dry-run":
            return GateVerdict(
                "allow",
                f"dry_run_would_ask:{reason}",
                risk_score=risk_score,
                would_ask_in_dry_run=True,
            )
        return GateVerdict("confirm", reason, risk_score=risk_score)

    def evaluate_sync(
        self,
        cmd: Command,
        *,
        target_element: Mapping[str, Any] | None = None,
        focused_element: Mapping[str, Any] | None = None,
        held_modifiers: bool = False,
    ) -> GateVerdict:
        """Synchronous helper for non-async callers (uses active decider or fresh loop)."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(
                self.evaluate(
                    cmd,
                    target_element=target_element,
                    focused_element=focused_element,
                    held_modifiers=held_modifiers,
                )
            )
        # Inside a running loop, evaluate deterministically with LocalDecider
        local_gate = SafetyGate(
            decider=self._local,
            mode=self.mode,
            platform=self.platform,
            confirmations=self.confirmations,
            fast_path=self.fast_path,
            risk_threshold=self.risk_threshold,
        )
        # Run coroutine synchronously via LocalDecider's non-yielding path
        coro = local_gate.evaluate(
            cmd,
            target_element=target_element,
            focused_element=focused_element,
            held_modifiers=held_modifiers,
        )
        try:
            coro.send(None)
        except StopIteration as stop:
            return stop.value
        finally:
            coro.close()
        return GateVerdict("confirm", "async_loop_fallback_confirm")
