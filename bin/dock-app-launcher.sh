#!/bin/bash
# Dock entry point, invoked from bin/ by the native stub or from a legacy bundle.

set -u

# Apple Silicon: LaunchServices starts this script-only bundle under Rosetta
# (x86_64). That arch preference is inherited down the process tree, so Pi's
# /bin/sh children run git/xcrun as x86_64 and fail with "unable to load
# libxcrun ... need 'x86_64'". Re-exec natively once before anything else.
if [ "$(/usr/sbin/sysctl -in sysctl.proc_translated 2>/dev/null)" = "1" ]; then
    if [ "${DECISIONS_ARM64_REEXEC_PID:-}" = "$$" ]; then
        echo "DecisionsAI could not relaunch as arm64." >&2
        exit 1
    fi
    # An app restart may inherit the previous launcher's environment. A marker
    # belongs only to the current process, whose PID survives exec.
    export DECISIONS_ARM64_REEXEC_PID=$$
    exec /usr/bin/arch -arm64 /bin/bash "$0" "$@"
fi

LAUNCHER_DIR="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
if [[ "$LAUNCHER_DIR" == */Contents/MacOS ]]; then
    APP_ROOT="$(cd "$LAUNCHER_DIR/../.." && pwd -P)" || exit 1
    PROJECT_ROOT="$(cd "$APP_ROOT/.." && pwd -P)" || exit 1
else
    PROJECT_ROOT="$(cd "$LAUNCHER_DIR/.." && pwd -P)" || exit 1
    APP_ROOT="$PROJECT_ROOT/decisions.app"
fi
LOG_DIR="$HOME/.decisions/logs"
LOG_FILE="$LOG_DIR/launcher.log"
RUN_DIR="$HOME/.decisions/run"
VENV_PYTHON="${VENV_PYTHON:-$HOME/.virtualenvs/decisions/bin/python}"

mkdir -p "$LOG_DIR" "$RUN_DIR"

# The dock wrapper captures stderr from native libraries as well as Python.
# Keep that useful crash trail bounded; Pipecat/loguru debug output otherwise
# grows this file indefinitely and creates avoidable disk churn while idle.
MAX_LAUNCHER_LOG_BYTES="${DECISIONSAI_LAUNCHER_LOG_MAX_BYTES:-10485760}"
if [ -f "$LOG_FILE" ]; then
    current_log_bytes=$(wc -c < "$LOG_FILE" | tr -d ' ')
    if [ "${current_log_bytes:-0}" -ge "$MAX_LAUNCHER_LOG_BYTES" ]; then
        rm -f "$LOG_FILE.3"
        [ ! -f "$LOG_FILE.2" ] || mv "$LOG_FILE.2" "$LOG_FILE.3"
        [ ! -f "$LOG_FILE.1" ] || mv "$LOG_FILE.1" "$LOG_FILE.2"
        mv "$LOG_FILE" "$LOG_FILE.1"
    fi
fi

# Restrict both newly rotated and existing launch logs without changing the app umask.
(umask 077; : >> "$LOG_FILE") && chmod 600 "$LOG_FILE" || exit 1
export DECISIONS_DOCK_APP=1
export DECISIONS_APP_BUNDLE="$APP_ROOT"
export DECISIONS_PROJECT_ROOT="$PROJECT_ROOT"

# shellcheck source=decisions-env.sh
source "$PROJECT_ROOT/bin/decisions-env.sh"

{
    echo "===== DecisionsAI dock launch $(date) ====="
    echo "Project root: $PROJECT_ROOT"

    LOCK_DIR="$RUN_DIR/launch.lock"
    if ! mkdir "$LOCK_DIR" 2>/dev/null; then
        lock_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
        if [ -n "$lock_pid" ] && kill -0 "$lock_pid" 2>/dev/null; then
            echo "DecisionsAI launch already in progress (PID $lock_pid) — requesting activation."
            touch "$RUN_DIR/activate.request"
            exit 0
        fi
        rm -rf "$LOCK_DIR"
        mkdir "$LOCK_DIR" 2>/dev/null || exit 0
    fi
    echo $$ > "$LOCK_DIR/pid"
    trap 'rm -rf "$LOCK_DIR"' EXIT

    if pgrep -f "${PROJECT_ROOT}/bin/start.py" > /dev/null 2>&1; then
        echo "DecisionsAI already running — requesting activation."
        touch "$RUN_DIR/activate.request"
        exit 0
    fi

    if [ ! -x "$PROJECT_ROOT/bin/decisions-run.sh" ]; then
        echo "Missing bin/decisions-run.sh"
        exit 1
    fi

    if [ ! -x "$VENV_PYTHON" ]; then
        echo "First launch — running setup in foreground."
        rm -rf "$LOCK_DIR"
        exec /bin/bash "$PROJECT_ROOT/bin/decisions.sh" --foreground
    fi

    echo "Starting DecisionsAI (dock mode)."
    rm -rf "$LOCK_DIR"
    trap - EXIT
    exec /bin/bash "$PROJECT_ROOT/bin/decisions-run.sh"
} >>"$LOG_FILE" 2>&1
