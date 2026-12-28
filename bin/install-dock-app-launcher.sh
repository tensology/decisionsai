#!/bin/bash
# Install the Dock .app launcher (delegates to bin/build-decisions-app.sh).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
exec "$SCRIPT_DIR/bin/build-decisions-app.sh" "$@"
