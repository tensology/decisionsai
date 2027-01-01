#!/bin/bash
# Foreground app runner — started detached from the setup terminal.

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$SCRIPT_DIR" || exit 1

# shellcheck source=decisions-env.sh
source "$SCRIPT_DIR/bin/decisions-env.sh"

VENV_DIR="${VENV_DIR:-$HOME/.virtualenvs/decisions}"
RUN_DIR="$HOME/.decisions/run"
LOG_DIR="$HOME/.decisions/logs"

mkdir -p "$RUN_DIR" "$LOG_DIR"

# shellcheck source=decisions-sidecar.sh
source "$SCRIPT_DIR/bin/decisions-sidecar.sh"

APP_PID=""
_CLEANED_UP=0

_on_exit() {
    if [ "$_CLEANED_UP" -eq 1 ]; then
        return 0
    fi
    _CLEANED_UP=1
    if [ -n "$APP_PID" ] && kill -0 "$APP_PID" 2>/dev/null; then
        kill "$APP_PID" 2>/dev/null || true
    fi
    if [ -x "$SCRIPT_DIR/bin/decisions-cleanup.sh" ]; then
        "$SCRIPT_DIR/bin/decisions-cleanup.sh" --main-pid "${APP_PID:-0}" --project-root "$SCRIPT_DIR" >>"$LOG_DIR/cleanup.log" 2>&1 || true
    else
        decisions_stop_sidecar
        rm -f "$RUN_DIR/decisions.pid" "$RUN_DIR/decisions-run.pid"
    fi
}
trap _on_exit EXIT INT TERM

# Prevent a second runner from spawning alongside a live instance.
if [ -f "$RUN_DIR/decisions-run.pid" ]; then
    existing_run_pid="$(cat "$RUN_DIR/decisions-run.pid" 2>/dev/null || true)"
    if [ -n "$existing_run_pid" ] && [ "$existing_run_pid" != "$$" ] && kill -0 "$existing_run_pid" 2>/dev/null; then
        echo "DecisionsAI runner already active (PID $existing_run_pid); exiting duplicate launch."
        exit 0
    fi
fi

echo $$ > "$RUN_DIR/decisions-run.pid"

export DECISIONS_PYTHON="$VENV_DIR/bin/python"

APP_EXEC="$VENV_DIR/bin/python"
if [[ "$OSTYPE" == darwin* ]] && [ -x "$SCRIPT_DIR/decisions.app/Contents/MacOS/DecisionsAI" ]; then
    APP_EXEC="$SCRIPT_DIR/decisions.app/Contents/MacOS/DecisionsAI"
    export DECISIONS_APP_BUNDLE="${DECISIONS_APP_BUNDLE:-$SCRIPT_DIR/decisions.app}"
fi

# Start DecisionsAI first so we can bind the sidecar to its PID via --parent-pid.
# Keep this shell alive so the EXIT trap sweeps workers and sidecar if DecisionsAI is killed.
"$APP_EXEC" bin/start.py &
APP_PID=$!
echo "$APP_PID" > "$RUN_DIR/decisions.pid"

decisions_start_sidecar "$SCRIPT_DIR" "$APP_PID"

wait "$APP_PID"
exit_code=$?
_on_exit
exit "$exit_code"
