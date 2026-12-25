"""Entry point for the PreToolUse hook command: ``python -m distr.core.substrate.hook_check``."""

from __future__ import annotations

from .hooks import main

if __name__ == "__main__":
    raise SystemExit(main())
