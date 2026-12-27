#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
APP_BUNDLE="$SCRIPT_DIR/DecisionsNotifier.app"
CONTENTS_DIR="$APP_BUNDLE/Contents"
MACOS_DIR="$CONTENTS_DIR/MacOS"
RESOURCES_DIR="$CONTENTS_DIR/Resources"
BIN_PATH="$MACOS_DIR/DecisionsNotifier"
ICON_SRC="$REPO_ROOT/decisions.app/Contents/Resources/icon.icns"

mkdir -p "$MACOS_DIR" "$RESOURCES_DIR"

cat > "$CONTENTS_DIR/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleDevelopmentRegion</key>
	<string>en</string>
	<key>CFBundleDisplayName</key>
	<string>DecisionsAI</string>
	<key>CFBundleExecutable</key>
	<string>DecisionsNotifier</string>
	<key>CFBundleIconFile</key>
	<string>icon.icns</string>
	<key>CFBundleIdentifier</key>
	<string>com.tensology.decisionsai.notifier</string>
	<key>CFBundleInfoDictionaryVersion</key>
	<string>6.0</string>
	<key>CFBundleName</key>
	<string>DecisionsAI</string>
	<key>CFBundlePackageType</key>
	<string>APPL</string>
	<key>CFBundleShortVersionString</key>
	<string>1.0.0</string>
	<key>CFBundleVersion</key>
	<string>1</string>
	<key>LSMinimumSystemVersion</key>
	<string>11.0</string>
	<key>LSUIElement</key>
	<true/>
	<key>NSHighResolutionCapable</key>
	<true/>
</dict>
</plist>
PLIST

if [ -f "$ICON_SRC" ]; then
    cp "$ICON_SRC" "$RESOURCES_DIR/icon.icns"
fi

/usr/bin/swiftc \
    -O \
    -module-cache-path /tmp/decisions_swift_modcache \
    -framework AppKit \
    -framework Foundation \
    -framework UserNotifications \
    "$SCRIPT_DIR/main.swift" \
    -o "$BIN_PATH"

chmod +x "$BIN_PATH"

IDENTITY="${DECISIONSAI_CODESIGN_IDENTITY:--}"
codesign --force --deep --identifier "com.tensology.decisionsai.notifier" --sign "$IDENTITY" "$APP_BUNDLE" >/dev/null 2>&1 || true

echo "Built $APP_BUNDLE"
