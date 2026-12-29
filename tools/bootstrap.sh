#!/bin/bash
# Устанавливает media-transcribe на этот Mac одной командой (`make bootstrap`): Homebrew-программы → зависимости →
# служба → сертификат подписи → приложение в строке меню → команда для агентов → ссылка навыка → проверка.
# Каждый шаг можно запускать повторно: что уже сделано, пропускается. Итог шага: «ок», «пропущено» (уже было или
# не нужно) или «не ок» (причина в строке; остальные шаги идут дальше, код выхода 1 в конце).
# Руками остаются ключ Krisp и мост (browser-bridge): в конце печатается, что сделать, со ссылками на docs/install.md.
# Не трогает: ключ Krisp, ~/Documents/media-transcribe, чужие файлы навыка.
# Запуск: tools/bootstrap.sh [--no-app | --app-only]   (откуда угодно; --no-app — без Swift: нет Xcode Command Line
# Tools; --app-only — только сертификат и приложение: так его пересобирает `media-transcribe update`)
# Пересобрать приложение, даже если сборка с этим номером уже стоит: MT_BOOTSTRAP_REBUILD=1 tools/bootstrap.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_NAME="MediaTranscribeBar"  # процесс приложения
APP_BUNDLE="Media Transcribe.app"
APP_DEST="${HOME}/Applications/${APP_BUNDLE}"
APP_OLD="${HOME}/Applications/MediaTranscribeBar.app"  # имя пакета до 22.12.2026
SKILL_SRC="${ROOT}/skills/media-transcribe"
SKILL_LINK="${HOME}/.claude/skills/media-transcribe"
CERT_NAME="media-transcribe dev"
WITH_APP=1
APP_ONLY=0
FAILED=0

usage() {
  echo "Использование: tools/bootstrap.sh [--no-app | --app-only]"
  echo "  --no-app     не собирать приложение в строке меню (нет Xcode Command Line Tools)"
  echo "  --app-only   только сертификат подписи и приложение"
}

for arg in "$@"; do
  case "${arg}" in
    --no-app) WITH_APP=0 ;;
    --app-only) APP_ONLY=1 ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "неизвестный аргумент: ${arg}" >&2
      usage >&2
      exit 2
      ;;
  esac
done

ok() { echo "ок: $*"; }
skip() { echo "пропущено: $*"; }
bad() {
  echo "не ок: $*" >&2
  FAILED=1
}

cd "${ROOT}"

step_brew() {
  if ! command -v brew >/dev/null 2>&1; then
    bad "Homebrew: brew не найден; поставьте его (https://brew.sh) и повторите"
    return 0
  fi
  if brew bundle check --file Brewfile >/dev/null 2>&1; then
    skip "Homebrew: всё из Brewfile уже стоит"
  elif brew bundle --file Brewfile; then
    ok "Homebrew: brew bundle"
  else
    bad "Homebrew: brew bundle не прошёл (вывод выше)"
  fi
}

step_sync() {
  if ! command -v uv >/dev/null 2>&1; then
    bad "uv: команды uv нет (ставится из Brewfile; проверьте шаг Homebrew)"
    return 0
  fi
  if uv sync; then ok "зависимости: uv sync"; else bad "зависимости: uv sync не прошёл"; fi
}

step_service() {
  if ! command -v uv >/dev/null 2>&1; then
    bad "служба: нет uv"
    return 0
  fi
  if uv run media-transcribe install; then ok "служба: media-transcribe install"; else bad "служба: install не прошёл"; fi
}

has_cert() {
  security find-identity -p codesigning 2>/dev/null | grep -q "\"${CERT_NAME}\""
}

step_cert() {
  if has_cert; then
    skip "сертификат «${CERT_NAME}» уже есть"
  elif tools/make-signing-identity.sh && has_cert; then
    ok "сертификат «${CERT_NAME}» создан"
  else
    bad "сертификат «${CERT_NAME}» не создан (tools/make-signing-identity.sh)"
  fi
}

installed_build() {
  /usr/libexec/PlistBuddy -c "Print :CFBundleVersion" "${APP_DEST}/Contents/Info.plist" 2>/dev/null || true
}

step_app() {
  if ! command -v swift >/dev/null 2>&1; then
    bad "приложение: нет Swift (xcode-select --install) — или запустите с --no-app"
    return 0
  fi
  local want
  want="$(git -C "${ROOT}" rev-list --count HEAD 2>/dev/null || echo 1)"
  if [[ "$(installed_build)" == "${want}" && "${MT_BOOTSTRAP_REBUILD:-0}" != "1" ]]; then
    skip "приложение: сборка ${want} уже в ~/Applications (пересобрать: MT_BOOTSTRAP_REBUILD=1)"
    return 0
  fi
  if ! app/scripts/bundle.sh; then
    bad "приложение: app/scripts/bundle.sh не прошёл"
    return 0
  fi
  mkdir -p "${HOME}/Applications"
  pkill -x "${APP_NAME}" || true
  # Свежие значок и имя — в базу LaunchServices сразу, иначе список приложений и Spotlight показывают старое.
  local lsregister="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
  if [[ -d "${APP_OLD}" ]]; then
    # Пакет со старым именем: его агент автозапуска снять, сам пакет убрать; новый пакет зарегистрирует агент заново.
    launchctl bootout "gui/$(id -u)/com.latark.media-transcribe.bar" 2>/dev/null || true
    "${lsregister}" -u "${APP_OLD}" 2>/dev/null || true
    rm -r "${APP_OLD}" && ok "приложение: старый пакет ${APP_OLD} убран"
  fi
  if ditto "app/build/${APP_BUNDLE}" "${APP_DEST}" && { "${lsregister}" -f "${APP_DEST}" || true; } && open "${APP_DEST}"; then
    ok "приложение: ${APP_DEST} (сборка ${want}), перезапущено"
  else
    bad "приложение: копия в ~/Applications или запуск не удались"
  fi
}

step_tool() {
  if ! command -v uv >/dev/null 2>&1; then
    bad "команда media-transcribe: нет uv"
    return 0
  fi
  if uv tool list 2>/dev/null | grep -q '^media-transcribe '; then
    skip "команда media-transcribe: uv tool уже стоит"
  elif uv tool install -e .; then
    ok "команда media-transcribe: uv tool install -e ."
  else
    bad "команда media-transcribe: uv tool install -e . не прошёл"
  fi
}

step_skill() {
  if [[ ! -d "${HOME}/.claude" ]]; then
    skip "навык: нет ~/.claude (Claude Code не стоит)"
  elif [[ -L "${SKILL_LINK}" ]]; then
    if [[ "$(readlink "${SKILL_LINK}")" == "${SKILL_SRC}" ]]; then
      skip "навык: ссылка ${SKILL_LINK} уже есть"
    else
      bad "навык: ${SKILL_LINK} — ссылка на другое место ($(readlink "${SKILL_LINK}")); не трогаю"
    fi
  elif [[ -e "${SKILL_LINK}" ]]; then
    bad "навык: ${SKILL_LINK} — папка или файл, а не ссылка; не трогаю (уберите или замените сами)"
  elif mkdir -p "${HOME}/.claude/skills" && ln -s "${SKILL_SRC}" "${SKILL_LINK}"; then
    ok "навык: ссылка ${SKILL_LINK}"
  else
    bad "навык: ссылку создать не удалось"
  fi
}

step_check() {
  if ! command -v uv >/dev/null 2>&1; then
    bad "проверка: нет uv"
    return 0
  fi
  if uv run media-transcribe doctor; then
    ok "проверка: media-transcribe doctor"
  else
    bad "проверка: media-transcribe doctor нашла проблемы (вывод выше)"
  fi
}

manual_steps() {
  echo
  echo "Остаётся сделать руками (их нельзя автоматизировать без вас):"
  # только наличие записи (без -w и -g); второе имя — прежнее
  if security find-generic-password -s media-transcribe-krisp -a token >/dev/null 2>&1 ||
    security find-generic-password -s expert-corpus-krisp -a token >/dev/null 2>&1; then
    echo "  - ключ Krisp: в Связке уже есть (docs/install.md#4-ключ-krisp)"
  else
    echo "  - по желанию ключ Krisp: шаг 4, docs/install.md#4-ключ-krisp (ключ спросят скрыто, в команде его не пишут)"
  fi
  echo "  - мост (browser-bridge) и вход в Krisp в Chrome: docs/install.md#5-мост-browser-bridge-и-вход-в-krisp"
  echo "  - по желанию: профиль Chrome для YouTube — docs/install.md#6-профиль-chrome-для-youtube;"
  echo "    проба Krisp после ключа и моста: uv run media-transcribe krisp probe --create (docs/install.md#9-проба-krisp)"
}

if [[ "${APP_ONLY}" == "1" ]]; then
  step_cert
  step_app
  exit "${FAILED}"
fi
step_brew
step_sync
step_service
if [[ "${WITH_APP}" == "1" ]]; then
  step_cert
  step_app
else
  skip "сертификат и приложение: --no-app"
fi
step_tool
step_skill
step_check
manual_steps

if [[ "${FAILED}" != "0" ]]; then
  echo
  echo "bootstrap: часть шагов не прошла (строки «не ок» выше); исправьте и запустите снова — готовое пропустится" >&2
  exit 1
fi
echo
echo "bootstrap: готово"
