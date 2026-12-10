#!/bin/bash
# Создаёт самоподписанный сертификат подписи кода «media-transcribe dev» в связке login и разрешает
# /usr/bin/codesign им пользоваться без вопросов. Нужен один раз на Mac: `app/scripts/bundle.sh` подписывает им
# приложение, и права (уведомления, автозапуск) переживают пересборку, потому что подпись одна и та же, а не
# ad-hoc с новым хешем каждый раз. Сертификат живёт 10 лет, закрытый ключ не покидает связку.
# Запуск: tools/make-signing-identity.sh   (повторный запуск ничего не делает, если сертификат уже есть)
set -euo pipefail

NAME="media-transcribe dev"
KEYCHAIN="$HOME/Library/Keychains/login.keychain-db"

if security find-identity -p codesigning 2>/dev/null | grep -q "\"$NAME\""; then
  echo "Сертификат «${NAME}» уже есть в связке — ничего не делаю."
  exit 0
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/mt-sign.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
PASS="$(openssl rand -hex 16)"

cat > "$WORK/openssl.cnf" <<CNF
[req]
distinguished_name = dn
x509_extensions = ext
prompt = no
[dn]
CN = $NAME
[ext]
basicConstraints = critical,CA:false
keyUsage = critical,digitalSignature
extendedKeyUsage = critical,codeSigning
CNF

# Системный openssl (LibreSSL): его pkcs12 читает `security import`; у openssl 3 из Homebrew нужен -legacy.
/usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -config "$WORK/openssl.cnf" \
  -keyout "$WORK/key.pem" -out "$WORK/cert.pem" 2>/dev/null
/usr/bin/openssl pkcs12 -export -inkey "$WORK/key.pem" -in "$WORK/cert.pem" \
  -out "$WORK/id.p12" -passout "pass:$PASS" -name "$NAME"

security import "$WORK/id.p12" -k "$KEYCHAIN" -P "$PASS" -T /usr/bin/codesign
echo "Готово: сертификат «${NAME}» в связке login. Проверка: security find-identity -p codesigning"
echo "Если codesign спросит пароль связки при первой сборке — «Всегда разрешать»."
