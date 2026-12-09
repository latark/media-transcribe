#!/bin/bash
# Собирает MediaTranscribeBar.app из `swift build -c release` и подписывает ad-hoc.
# Кладёт значок (scripts/make-icon.swift → AppIcon.icns) и агент автозапуска
# Contents/Library/LaunchAgents/<id>.plist (регистрирует само приложение через SMAppService).
# Результат: app/build/MediaTranscribeBar.app. Без песочницы; LSUIElement — приложения нет в Dock.
# Запуск: app/scripts/bundle.sh   (откуда угодно)
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME="MediaTranscribeBar"
BUNDLE_ID="com.latark.media-transcribe.bar"
VERSION="${MT_BAR_VERSION:-0.1.0}"
OUT="$APP_DIR/build/$NAME.app"

cd "$APP_DIR"
swift build -c release
BIN_DIR="$(swift build -c release --show-bin-path)"

rm -rf "$OUT"
mkdir -p "$OUT/Contents/MacOS" "$OUT/Contents/Resources" "$OUT/Contents/Library/LaunchAgents"
cp "$BIN_DIR/$NAME" "$OUT/Contents/MacOS/$NAME"

# Значок приложения: рисуется скриптом (около 3 с), без закоммиченных бинарников.
ICON_TMP="$(mktemp -d "${TMPDIR:-/tmp}/mt-icon.XXXXXX")"
trap 'rm -rf "$ICON_TMP"' EXIT
swift "$APP_DIR/scripts/make-icon.swift" "$ICON_TMP" >/dev/null
iconutil -c icns "$ICON_TMP/AppIcon.iconset" -o "$OUT/Contents/Resources/AppIcon.icns"

# Агент автозапуска для SMAppService.agent(plistName:). KeepAlive/SuccessfulExit=false:
# после сбоя launchd поднимает заново, после «Выйти» (код 0) — нет, до следующего входа.
cat > "$OUT/Contents/Library/LaunchAgents/$BUNDLE_ID.plist" <<AGENT
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$BUNDLE_ID</string>
    <key>BundleProgram</key><string>Contents/MacOS/$NAME</string>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key><false/>
    </dict>
    <key>ProcessType</key><string>Interactive</string>
    <key>AssociatedBundleIdentifiers</key>
    <array>
        <string>$BUNDLE_ID</string>
    </array>
</dict>
</plist>
AGENT
plutil -lint "$OUT/Contents/Library/LaunchAgents/$BUNDLE_ID.plist" >/dev/null

cat > "$OUT/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>Media Transcribe</string>
    <key>CFBundleDisplayName</key><string>Media Transcribe</string>
    <key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
    <key>CFBundleExecutable</key><string>$NAME</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>$VERSION</string>
    <key>CFBundleVersion</key><string>$VERSION</string>
    <key>CFBundleIconFile</key><string>AppIcon</string>
    <key>LSMinimumSystemVersion</key><string>15.0</string>
    <key>LSUIElement</key><true/>
    <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST

# Ad-hoc подпись: без песочницы и без записей прав (entitlements).
codesign --force --sign - --identifier "$BUNDLE_ID" "$OUT"
codesign --verify --strict "$OUT"
echo "Собрано: $OUT"
