#!/usr/bin/env python3
"""CLI helper for live jank tagging and single-file timeline export of Base Jump runs.

Examples:
    python bin/base_jump_log.py tag wrong "Clicked Pearl instead of LP ES-6"
    python bin/base_jump_log.py tag blocked "Stalled 5s and clicked blind" --step 4
    python bin/base_jump_log.py tag sloppy "Narrated 20s before calling tool"
    python bin/base_jump_log.py export --format json
    python bin/base_jump_log.py export --format html --out /tmp/run_report.html
    python bin/base_jump_log.py list
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from distr.core.agent.services.live.diagnostic_log import _cli_main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(_cli_main())
