#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
PY_BIN="${PYO3_PYTHON:-$HOME/.virtualenvs/decisions/bin/python}"

if [ ! -x "$PY_BIN" ]; then
    echo "Python interpreter not found at $PY_BIN" >&2
    exit 1
fi

EXT_SUFFIX="$("$PY_BIN" -c "import sysconfig; print(sysconfig.get_config_var('EXT_SUFFIX'))")"
PURELIB="$("$PY_BIN" -c "import sysconfig; print(sysconfig.get_paths()['purelib'])")"

(
    cd "$ROOT_DIR"
    PYO3_PYTHON="$PY_BIN" cargo build \
        --release \
        --features extension-module
)

if [ -f "$ROOT_DIR/target/release/libdecisions_native.dylib" ]; then
    SRC="$ROOT_DIR/target/release/libdecisions_native.dylib"
elif [ -f "$ROOT_DIR/target/release/libdecisions_native.so" ]; then
    SRC="$ROOT_DIR/target/release/libdecisions_native.so"
else
    echo "Built library not found in $ROOT_DIR/target/release" >&2
    exit 1
fi

DEST="$PURELIB/decisions_native${EXT_SUFFIX}"
cp -f "$SRC" "$DEST"
echo "Installed $DEST"
