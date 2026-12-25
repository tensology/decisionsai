#!/usr/bin/env python3
"""Import reference-repo skills into the DecisionsAI catalog.

Thin CLI over ``distr.core.skills.importer``.

Usage (from DecisionsAI/):
  python skills/import_skills.py --dry-run
  python skills/import_skills.py
  python skills/import_skills.py --json
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.skills.importer import main

if __name__ == "__main__":
    raise SystemExit(main())
