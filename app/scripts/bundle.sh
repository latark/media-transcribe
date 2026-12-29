#!/bin/bash
# Собирает «Media Transcribe.app» (исполняемый файл — MediaTranscribeBar) из `swift build -c release` и подписывает: сертификатом «media-transcribe dev»
# из связки (его создаёт tools/make-signing-identity.sh), а если его нет — ad-hoc. Постоянная подпись нужна, чтобы
# разрешения и автозапуск не сбрасывались при каждой пересборке. CFBundleVersion — число коммитов в ветке.
# Кладёт значок (scripts/make-icon.swift → AppIcon.icns) и агент автозапуска
# Contents/Library/LaunchAgents/<id>.plist (регистрирует само приложение через SMAppService).
# После подписи печатает `codesign -d -r-` и сверяет требование к подписи с эталоном вне репозитория
# (scripts/requirement.sh; первая подписанная сборка его записывает): изменилось или ad-hoc — громкое предупреждение.
# Результат: app/build/Media Transcribe.app. Без песочницы; LSUIElement — приложения нет в Dock.
# Запуск: app/scripts/bundle.sh   (откуда угодно)
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME="MediaTranscribeBar"  # исполняемый файл и процесс (pkill -x)
# Имя пакета = CFBundleDisplayName: только так Finder, Spotlight и список приложений показывают «Media Transcribe»,
# а не имя файла (macOS берёт перевод имени, лишь когда имя файла совпадает с названием).
BUNDLE_FILE="Media Transcribe"
BUNDLE_ID="com.latark.media-transcribe.bar"
# Версия приложения — та же, что у пакета (`__version__`).
VERSION="${MT_BAR_VERSION:-$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$APP_DIR/../src/media_transcribe/__init__.py")}"
# Монотонный номер сборки: macOS сравнивает его при обновлении. Вне git (архив исходников) — 1.
BUILD="${MT_BAR_BUILD:-$(git -C "$APP_DIR" rev-list --count HEAD 2>/dev/null || echo 1)}"
SIGN_IDENTITY="${MT_BAR_SIGN_IDENTITY:-media-transcribe dev}"
OUT="$APP_DIR/build/$BUNDLE_FILE.app"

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

# Переводы имени (en, ru) — то же «Media Transcribe»: с LSHasLocalizedDisplayName имя не зависит от языка системы.
for lang in en ru; do
  mkdir -p "$OUT/Contents/Resources/$lang.lproj"
  printf '"CFBundleDisplayName" = "Media Transcribe";\n"CFBundleName" = "Media Transcribe";\n' \
    > "$OUT/Contents/Resources/$lang.lproj/InfoPlist.strings"
done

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
    <key>CFBundleVersion</key><string>$BUILD</string>
    <key>CFBundleIconFile</key><string>AppIcon</string>
    <key>LSHasLocalizedDisplayName</key><true/>
    <key>LSMinimumSystemVersion</key><string>15.0</string>
    <key>LSUIElement</key><true/>
    <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST

# Подпись без песочницы и без записей прав (entitlements). Есть сертификат подписи кода с этим именем —
# подписываем им, иначе ad-hoc (`-`): работает, но хеш подписи каждый раз новый.
if security find-identity -p codesigning 2>/dev/null | grep -q "\"$SIGN_IDENTITY\""; then
  SIGN_WITH="$SIGN_IDENTITY"
  echo "Подпись: сертификат «${SIGN_IDENTITY}»"
else
  SIGN_WITH="-"
  echo "Подпись: ad-hoc (сертификата «${SIGN_IDENTITY}» нет; создать: tools/make-signing-identity.sh)"
fi
codesign --force --sign "$SIGN_WITH" --identifier "$BUNDLE_ID" "$OUT"
codesign --verify --strict "$OUT"
# Требование к подписи против эталона вне репозитория: изменилось или ad-hoc — громкое предупреждение (разрешения).
"$APP_DIR/scripts/requirement.sh" "$OUT"
echo "Собрано: $OUT (версия $VERSION, сборка $BUILD)"
