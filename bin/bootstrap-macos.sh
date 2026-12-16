#!/bin/bash
# User-owned runtime: no Homebrew, sudo, or changes to the user's shell required.
# Skips Micromamba + Conda-Forge download (~140+ MB) when Python's sounddevice
# wheel already bundles PortAudio and macOS native afconvert is present, unless
# DECISIONS_REQUIRE_CONDA_AUDIO=1 is explicitly set.
source "$(dirname "${BASH_SOURCE[0]}")/bootstrap-python.sh" || return 1
export PATH="$RUNTIME_DIR/system/bin:$RUNTIME_DIR/bin:$PATH"

_has_native_portaudio() {
    "$PYTHON_CMD" -c "import _sounddevice_data, pathlib; p = pathlib.Path(_sounddevice_data.__file__).parent; raise SystemExit(0 if any(p.rglob('*portaudio*')) else 1)" >/dev/null 2>&1
}

if ! command -v brew >/dev/null 2>&1; then
    if [ "${DECISIONS_REQUIRE_CONDA_AUDIO:-0}" = "1" ] || { ! _has_native_portaudio && [ ! -f "$RUNTIME_DIR/system/lib/libportaudio.dylib" ]; }; then
        if [ ! -x "$RUNTIME_DIR/bin/micromamba" ]; then
            case "$(uname -m)" in
                arm64) MAMBA_PLATFORM=osx-arm64 ;;
                x86_64) MAMBA_PLATFORM=osx-64 ;;
                *) echo 'Unsupported macOS architecture' >&2; exit 1 ;;
            esac
            curl -fsSL --proto '=https' --proto-redir '=https' "https://micro.mamba.pm/api/micromamba/$MAMBA_PLATFORM/latest" -o "$RUNTIME_DIR/micromamba.tar.bz2" || return 1
            tar -xjf "$RUNTIME_DIR/micromamba.tar.bz2" -C "$RUNTIME_DIR" bin/micromamba || return 1
        fi
        if [ ! -f "$RUNTIME_DIR/system/lib/libportaudio.dylib" ] || { [ "${DECISIONS_REQUIRE_CONDA_AUDIO:-0}" = "1" ] && [ ! -x "$RUNTIME_DIR/system/bin/ffmpeg" ]; }; then
            "$RUNTIME_DIR/bin/micromamba" create -y -p "$RUNTIME_DIR/system" -c conda-forge portaudio ffmpeg pkg-config || return 1
        fi
    fi
    if [ -d "$RUNTIME_DIR/system/lib" ]; then
        export CFLAGS="-I$RUNTIME_DIR/system/include ${CFLAGS:-}"
        export LDFLAGS="-L$RUNTIME_DIR/system/lib -Wl,-rpath,$RUNTIME_DIR/system/lib ${LDFLAGS:-}"
        export PKG_CONFIG_PATH="$RUNTIME_DIR/system/lib/pkgconfig:${PKG_CONFIG_PATH:-}"
    fi
fi
