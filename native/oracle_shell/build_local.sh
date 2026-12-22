#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$ROOT_DIR/dist"

swiftc -O \
    -module-cache-path /tmp/swift-module-cache \
    -framework AppKit \
    -framework Metal \
    -framework MetalKit \
    -framework CoreGraphics \
    -framework ImageIO \
    -framework UniformTypeIdentifiers \
    "$ROOT_DIR/Sources/OracleShell/main.swift" \
    -o "$ROOT_DIR/dist/decisionsai-oracle-shell"

echo "Built $ROOT_DIR/dist/decisionsai-oracle-shell"
