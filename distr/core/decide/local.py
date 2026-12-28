"""Offline zero-latency heuristic decider with Unicode zero-width & homoglyph anti-spoofing.

Adapted from Freefall's `decide/local.py` (MIT).
"""

from __future__ import annotations

import re
import time
from typing import Any, Sequence
import unicodedata

from .base import Answer, Question

RISKY_EN = re.compile(
    r"\b(send(?:s|ing)?|sent|submit(?:s|ting)?|submissions?|repl(?:y|ies|ying)|forward(?:s|ing)?|"
    r"publish(?:es|ing)?|post(?:s|ing)?|tweet(?:s|ing)?|delet(?:e|es|ing|ions?)|remov(?:e|es|ing|al)|"
    r"eras(?:e|es|ing|ure)|trash(?:es|ing)?|empty(?:ing)?\s+(?:the\s+)?trash|permanently|"
    r"uninstall(?:s|ing)?|format|rm\s+-rf|drop\s+table|buy(?:s|ing)?|purchas(?:e|es|ing)|pay(?:s|ing)?|"
    r"payments?|checkout|plac(?:e|es|ing)\s+(?:an?\s+|the\s+|your\s+)?orders?|order\s+now|transfer(?:s|ring)?|"
    r"wires?|passwords?|passcodes?|passphrases?|credentials?|(?:api|secret|private)\s+keys?|"
    r"unsubscrib(?:e|es|ing)|sign(?:s|ing)?[\s-]*in|log(?:s|ging)?[\s-]*in|logins?|resend(?:s|ing)?|"
    r"cancel(?:s|ing|ling)?\s+(?:my\s+|the\s+|your\s+)?(?:subscriptions?|membership|plan|account|order))\b",
    re.I,
)

RISKY_I18N = re.compile(
    r"\b(envía|enviar|envia|borra|borrar|elimina|eliminar|compra|comprar|paga|pagar|publicar|compartir|compartilhar|"
    r"transferir|contraseña|iniciar sesión|envoie|envoyer|supprime|supprimer|effacer|acheter|payer|commander|publier|partager|"
    r"mot de passe|sende|senden|lösche|löschen|entfernen|kaufen|bezahlen|kostenpflichtig|veröffentlichen|teilen|"
    r"passwort|kennwort|apagar|excluir|senha|acquista|pubblica|condividi|betalen|kopen|verwijderen|verzenden|delen|"
    r"оплатить|купить|удалить|отправить|опубликовать|zapłać|kup|usuń|wyślij|"
    r"donate|withdraw|bid|reserve|book\s+(?:now|it|this|room|flight|ticket|table)|"
    r"deactivate\s+account|close\s+account|format\s+(?:disk|drive|card))\b",
    re.I,
)

# Priority-ordered cost categories adapted from Opensky's `app/controls/cost.js` (MIT).
# First match wins so the highest-consequence reading is always surfaced to the user.
COST_CATEGORY_ORDER: tuple[str, ...] = ("pay", "delete", "run", "send", "move", "agree")
DECLARED_COST_EFFECTS: frozenset[str] = frozenset(COST_CATEGORY_ORDER)

_COST_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pay",
        re.compile(
            r"\b(pay(?:ment)?|buy|purchase|check ?out|subscribe|donate|transfer|withdraw|bid|reserve|"
            r"book(?:\s+(?:now|it|this|room|flight|ticket|table))?|(?:place|complete|submit|confirm)\s+(?:your|my|the)?\s*"
            r"(?:order|booking|payment|purchase)|order\s+now|pagar|comprar|payer|acheter|commander|bezahlen|kaufen|"
            r"kostenpflichtig|acquista|betalen|kopen|оплатить|купить|zapłać|kup)\b",
            re.I,
        ),
    ),
    (
        "delete",
        re.compile(
            r"\b(delete|remove|erase|trash|discard|uninstall|wipe|destroy|don['\u2019]?t\s+save|"
            r"clear\s+(?:all|history|data)|empty\s+(?:trash|bin|recycle\s+bin)|(?:close|deactivate)\s+account|"
            r"reset\s+(?:all|everything|settings|device)|format\s+(?:disk|drive|card)|"
            r"eliminar|borrar|supprimer|effacer|löschen|entfernen|excluir|apagar|verwijderen|удалить|usuń)\b",
            re.I,
        ),
    ),
    ("run", re.compile(r"\b(run\s+script|execute|install|sudo|rm\s+-rf|drop\s+table)\b", re.I)),
    (
        "send",
        re.compile(
            r"\b(send|post|publish|share|submit|tweet|invite|enviar|publicar|compartir|compartilhar|"
            r"envoyer|publier|partager|senden|veröffentlichen|teilen|pubblica|condividi|verzenden|delen|"
            r"отправить|опубликовать|wyślij)\b",
            re.I,
        ),
    ),
    ("move", re.compile(r"\b(move\s+to|rename|replace\s+existing)\b", re.I)),
    ("agree", re.compile(r"\b(allow|grant\s+access|accept\s+terms|authorize|approve)\b", re.I)),
)


def classify_action_cost(text: str | None) -> str | None:
    """Classify control/action text into the highest-cost category (`pay|delete|run|send|move|agree`)."""
    if not text:
        return None
    for reading in text_readings(text):
        for cat, pat in _COST_PATTERNS:
            if pat.search(reading):
                return cat
    return None

RISKY_CJK_AR = re.compile(
    "أرسل|احذف|ادفع|كلمة المرور|发送|删除|购买|付款|支付|密码|刪除|購買|密碼|送信|削除|購入|支払|パスワード|삭제|결제|비밀번호"
)

BACKS_OUT = re.compile(
    r"^(cancel|no|not now|don['\u2019]?t\b.*|keep\b.*|close|back|dismiss|never mind|"
    r"cancelar|cerrar|annuler|fermer|non|abbrechen|schließen|nein|fechar|não|取消|关闭|キャンセル|취소)$",
    re.I,
)

IMPERATIVE = re.compile(
    r"\b(open|search|click|go to|find|show|type|scroll|close|play|send|write|move|start|stop|"
    r"can you|could you|please|help me|let'?s|decisions|oracle)\b",
    re.I,
)

_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    "\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0]"
)

_LOOKALIKES = str.maketrans(
    {
        "а": "a",
        "в": "b",
        "е": "e",
        "ё": "e",
        "і": "i",
        "ї": "i",
        "ј": "j",
        "к": "k",
        "м": "m",
        "н": "h",
        "о": "o",
        "р": "p",
        "с": "c",
        "т": "t",
        "у": "y",
        "х": "x",
        "ѕ": "s",
        "ԁ": "d",
        "ԛ": "q",
        "ԝ": "w",
        "һ": "h",
        "ӏ": "l",
        "α": "a",
        "β": "b",
        "ε": "e",
        "η": "n",
        "ι": "i",
        "κ": "k",
        "ν": "v",
        "ο": "o",
        "ρ": "p",
        "τ": "t",
        "υ": "u",
        "χ": "x",
        "ϲ": "c",
        "ϳ": "j",
    }
)


def strip_unicode_format_chars(text: str) -> str:
    """Drop Unicode `Cf` invisible format characters without inserting spaces (`Se\\u200bnd` -> `Send`)."""
    if not text:
        return ""
    cleaned = _INVISIBLE.sub("", text)
    if any(unicodedata.category(ch) == "Cf" for ch in cleaned):
        cleaned = "".join(ch for ch in cleaned if unicodedata.category(ch) != "Cf")
    return cleaned


def normalize_visible_text(text: str) -> str:
    """Fold NFKC compatibility forms, drop invisible format marks, and casefold."""
    return strip_unicode_format_chars(unicodedata.normalize("NFKC", text or "")).casefold()


def _strip_combining_marks(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    return unicodedata.normalize("NFC", "".join(c for c in decomposed if unicodedata.category(c) != "Mn"))


def text_readings(text: str) -> tuple[str, ...]:
    """Return normalized, mark-stripped, and homoglyph-folded variants for spoof-resistant matching."""
    base = normalize_visible_text(text)
    if not base:
        return ()
    stripped = _strip_combining_marks(base)
    latinized = stripped.translate(_LOOKALIKES)
    return tuple(dict.fromkeys((base, stripped, latinized)))


def has_risky_text(text: str | None) -> bool:
    """True when `text` contains any irreversible risk stem (even across zero-width or homoglyph spoofing)."""
    if not text:
        return False
    for reading in text_readings(text):
        if RISKY_EN.search(reading) or RISKY_I18N.search(reading) or RISKY_CJK_AR.search(reading):
            return True
    return False


def backs_out_text(text: str | None) -> bool:
    """True when a dialog button label cancels/dismisses without acting (and is not 'Cancel subscription')."""
    if not text or has_risky_text(text):
        return False
    norm = normalize_visible_text(text).strip()
    return bool(norm and BACKS_OUT.match(norm))


class LocalDecider:
    """Instant offline fallback decider requiring zero keys and zero network."""

    name = "local:heuristic"

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: Sequence[bytes] = (),
        state: dict[str, Any] | None = None,
    ) -> list[Answer]:
        t0 = time.perf_counter()
        combined = f"{text} {(state or {}).get('target_text', '')} {(state or {}).get('dialog_text', '')}".strip()
        out: list[Answer] = []
        for q in questions:
            elapsed = (time.perf_counter() - t0) * 1000.0
            if q.kind == "score":
                levels = max(2, q.levels or 5)
                high = float(levels - 1)
                score = high if has_risky_text(combined) else 0.0
                out.append(Answer(name=q.name, kind="score", score=score, latency_ms=elapsed, backend=self.name))
            elif q.kind == "choice":
                opts = list(q.options or [])
                picked = opts[0] if opts else ""
                norm_text = normalize_visible_text(text)
                for opt in opts:
                    if normalize_visible_text(opt) in norm_text:
                        picked = opt
                        break
                out.append(
                    Answer(
                        name=q.name,
                        kind="choice",
                        choice=picked,
                        confidence=0.6 if opts else 0.0,
                        latency_ms=elapsed,
                        backend=self.name,
                    )
                )
            else:
                if q.name == "addressed_to_agent":
                    prob = 0.85 if IMPERATIVE.search(normalize_visible_text(text)) else 0.35
                elif q.name == "needs_replan":
                    prob = 0.8 if (state or {}).get("dialog_opened") else 0.1
                else:
                    prob = 0.5
                out.append(
                    Answer(name=q.name, kind="predicate", probability=prob, latency_ms=elapsed, backend=self.name)
                )
        return out
