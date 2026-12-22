#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$ROOT_DIR/dist"

swiftc -O \
    -module-cache-path /tmp/swift-module-cache \
    -framework Vision \
    -framework CoreGraphics \
    -framework ImageIO \
    -framework Foundation \
    "$ROOT_DIR/Sources/AneOcr/main.swift" \
    -o "$ROOT_DIR/dist/decisionsai-ane-ocr"

echo "Built $ROOT_DIR/dist/decisionsai-ane-ocr"
