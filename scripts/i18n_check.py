#!/usr/bin/env python3
"""Strict CI validator and pseudolocalization generator for DecisionsAI locales.

Checks:
1. 100% key parity across en, es, fr, ar in every namespace file.
2. Exact interpolation placeholder parity ({count}, {name}, etc.).
3. Arabic 6-form CLDR plural completeness (zero, one, two, few, many, other).
4. Glossary lock verification against distr/core/locales/glossary.json.
5. Optional --pseudo flag generating expanded en-XA strings (+35%) for overflow QA.

Usage:
    python scripts/i18n_check.py --strict
    python scripts/i18n_check.py --pseudo
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Set

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.i18n import (  # noqa: E402
    DEFAULT_LANGUAGE,
    LOCALES_DIR,
    NAMESPACES,
    SUPPORTED_LANGUAGES,
    SUPPORTED_LANGUAGE_CODES,
)

PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")
ARABIC_PLURAL_FORMS = {"zero", "one", "two", "few", "many", "other"}
LATIN_PLURAL_FORMS = {"one", "other"}
OTHER_ONLY_PLURAL_FORMS = {"other"}

_PSEUDO_MAP = str.maketrans(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "àbçdéfghîjklmnøpqrstûvwxÿzÀBÇDÉFGHÎJKLMNØPQRSTÛVWXŸZ",
)


def pseudolocalize(text: str) -> str:
    """Transform an English string into an accented +35% expanded test string."""
    parts = re.split(r"(\{[a-zA-Z0-9_]+\})", text)
    transformed = "".join(
        part if part.startswith("{") and part.endswith("}") else part.translate(_PSEUDO_MAP)
        for part in parts
    )
    pad_len = max(2, int(len(text) * 0.35))
    pad = "·" * min(pad_len, 12)
    return f"[{transformed} {pad}]"


def _placeholders(value: str) -> Set[str]:
    return set(PLACEHOLDER_RE.findall(value))


def validate_locales(*, allow_incomplete_app_strings: bool = False) -> List[str]:
    errors: List[str] = []

    glossary_path = LOCALES_DIR / "glossary.json"
    if not glossary_path.exists():
        errors.append("Missing distr/core/locales/glossary.json")
        glossary: Dict[str, Any] = {}
    else:
        glossary = json.loads(glossary_path.read_text(encoding="utf-8"))

    for ns in NAMESPACES:
        en_path = LOCALES_DIR / DEFAULT_LANGUAGE / f"{ns}.json"
        if not en_path.exists():
            errors.append(f"Missing base namespace file: {en_path.relative_to(ROOT)}")
            continue
        en_data = json.loads(en_path.read_text(encoding="utf-8"))
        en_keys = set(en_data.keys())

        for lang in SUPPORTED_LANGUAGE_CODES:
            if lang == DEFAULT_LANGUAGE:
                continue
            loc_path = LOCALES_DIR / lang / f"{ns}.json"
            if not loc_path.exists():
                errors.append(f"Missing locale file: {loc_path.relative_to(ROOT)}")
                continue
            loc_data = json.loads(loc_path.read_text(encoding="utf-8"))
            loc_keys = set(loc_data.keys())

            if ns == "app_strings":
                present = len(loc_keys & en_keys)
                coverage = f"{lang}/{ns}: {present}/{len(en_keys)}"
                print(f"  coverage {coverage}")
                if present != len(en_keys) and not allow_incomplete_app_strings:
                    errors.append(f"[{lang}/{ns}] Missing {len(en_keys) - present} English keys")
            else:
                for missing in sorted(en_keys - loc_keys):
                    errors.append(f"[{lang}/{ns}] Missing key: {missing}")
            for extra in sorted(loc_keys - en_keys):
                errors.append(f"[{lang}/{ns}] Orphan key not in English: {extra}")

            for key in sorted(en_keys & loc_keys):
                en_val = en_data[key]
                loc_val = loc_data[key]

                if isinstance(en_val, dict):
                    if not isinstance(loc_val, dict):
                        errors.append(f"[{lang}/{ns}] Key '{key}' must be a plural object")
                        continue
                    plural_rule = SUPPORTED_LANGUAGES[lang].get("plural_rule", "latin")
                    if plural_rule == "arabic":
                        required_forms = ARABIC_PLURAL_FORMS
                    elif plural_rule == "other_only":
                        required_forms = OTHER_ONLY_PLURAL_FORMS
                    else:
                        required_forms = LATIN_PLURAL_FORMS
                    missing_forms = required_forms - set(loc_val.keys())
                    if missing_forms:
                        errors.append(
                            f"[{lang}/{ns}] Plural key '{key}' missing CLDR forms: {sorted(missing_forms)}"
                        )
                    en_ph = _placeholders(str(en_val.get("other", "")))
                    for form, text in loc_val.items():
                        if not isinstance(text, str) or not text.strip():
                            errors.append(f"[{lang}/{ns}] Plural key '{key}.{form}' is empty")
                            continue
                        # Arabic zero/one/two may omit {count} idiomatically (e.g. "عنصران").
                        if lang == "ar" and form in {"zero", "one", "two"}:
                            continue
                        loc_ph = _placeholders(text)
                        if loc_ph != en_ph:
                            errors.append(
                                f"[{lang}/{ns}] Placeholder mismatch in '{key}.{form}': expected {sorted(en_ph)}, got {sorted(loc_ph)}"
                            )
                else:
                    if not isinstance(loc_val, str) or not loc_val.strip():
                        errors.append(f"[{lang}/{ns}] Key '{key}' must be a non-empty string")
                        continue
                    en_ph = _placeholders(str(en_val))
                    loc_ph = _placeholders(loc_val)
                    if loc_ph != en_ph:
                        errors.append(
                            f"[{lang}/{ns}] Placeholder mismatch in '{key}': expected {sorted(en_ph)}, got {sorted(loc_ph)}"
                        )

                    # Check glossary lock on exact-match English terms.
                    terms = glossary.get("terms") or {}
                    if en_val in terms and lang in terms[en_val]:
                        expected_term = terms[en_val][lang]
                        if loc_val != expected_term:
                            errors.append(
                                f"[{lang}/{ns}] Glossary lock violation on '{key}' ('{en_val}'): "
                                f"expected '{expected_term}', got '{loc_val}'"
                            )

    return errors


def build_pseudolocale() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for ns in NAMESPACES:
        en_data = json.loads((LOCALES_DIR / DEFAULT_LANGUAGE / f"{ns}.json").read_text(encoding="utf-8"))
        for k, v in en_data.items():
            if isinstance(v, dict):
                out[k] = {form: pseudolocalize(str(txt)) for form, txt in v.items()}
            else:
                out[k] = pseudolocalize(str(v))
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate DecisionsAI locale catalogs.")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero on any violation.")
    parser.add_argument("--allow-incomplete-app-strings", action="store_true",
                        help="Validate a partial translation import while reporting its coverage.")
    parser.add_argument("--pseudo", action="store_true", help="Emit pseudolocalized en-XA catalog JSON.")
    args = parser.parse_args()

    if args.pseudo:
        print(json.dumps(build_pseudolocale(), indent=2, ensure_ascii=False))
        return 0

    errors = validate_locales(allow_incomplete_app_strings=args.allow_incomplete_app_strings)
    if errors:
        print(f"i18n validation FAILED with {len(errors)} error(s):")
        for err in errors:
            print(f"  - {err}")
        return 1 if args.strict else 0

    langs_label = ", ".join(SUPPORTED_LANGUAGE_CODES)
    scope = "partial app strings permitted" if args.allow_incomplete_app_strings else "100% key parity"
    print(f"i18n validation PASSED ({langs_label}: {scope}, placeholders, CLDR plurals, glossary lock).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
