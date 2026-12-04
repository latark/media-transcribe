#!/bin/bash
# Собирает MediaTranscribeBar.app из `swift build -c release` и подписывает ad-hoc.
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
mkdir -p "$OUT/Contents/MacOS" "$OUT/Contents/Resources"
cp "$BIN_DIR/$NAME" "$OUT/Contents/MacOS/$NAME"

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
