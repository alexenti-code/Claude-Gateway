#!/usr/bin/env bash
#
# Генерация локального CA и серверного сертификата для шлюза (127.0.0.1:8443).
#
# Идемпотентность: если файлы уже есть, скрипт ничего не делает.
# Перегенерировать принудительно: ./gen_cert.sh --force
#
# ВАЖНО: скрипт НЕ выполняет sudo и НЕ добавляет сертификат в доверенные.
# В конце печатается готовая команда — её нужно выполнить вручную (см. README).

set -euo pipefail

cd "$(dirname "$0")"

CERTS_DIR="certs"
FORCE=0

for arg in "$@"; do
  case "$arg" in
    --force|-f) FORCE=1 ;;
    -h|--help)
      echo "Использование: $0 [--force]"
      echo "  --force  перегенерировать сертификаты, даже если они уже существуют"
      exit 0
      ;;
    *)
      echo "Неизвестный аргумент: $arg" >&2
      exit 2
      ;;
  esac
done

if ! command -v openssl >/dev/null 2>&1; then
  echo "ОШИБКА: openssl не найден в PATH" >&2
  exit 1
fi

CA_KEY="$CERTS_DIR/ca.key"
CA_CRT="$CERTS_DIR/ca.crt"
SRV_KEY="$CERTS_DIR/server.key"
SRV_CRT="$CERTS_DIR/server.crt"
SRV_CSR="$CERTS_DIR/server.csr"
SRV_EXT="$CERTS_DIR/server.ext"

# Сроки: CA 3650 дней, листовой сертификат 825 дней (лимит публичных CA для листовых;
# Chromium на macOS относится к таким сертификатам лояльно).
CA_DAYS=3650
SRV_DAYS=825

mkdir -p "$CERTS_DIR"

if [ -f "$CA_KEY" ] && [ -f "$CA_CRT" ] && [ -f "$SRV_KEY" ] && [ -f "$SRV_CRT" ] && [ "$FORCE" -ne 1 ]; then
  echo "Сертификаты уже существуют — ничего не делаю (перегенерировать: $0 --force)."
  echo "Доверие текущему пользователю (без sudo): security add-trusted-cert -r trustRoot -k \"\$HOME/Library/Keychains/login.keychain-db\" \"$PWD/$CA_CRT\""
  exit 0
fi

cat > "$SRV_EXT" <<'EOF'
basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = IP:127.0.0.1, DNS:localhost
subjectKeyIdentifier = hash
EOF

echo "==> Создаю локальный CA (CN=Claude Desktop Gateway Local CA, $CA_DAYS дней)"
# -addext: macOS-овый LibreSSL не умеет -extfile у req, зато умеет -addext.
openssl genrsa -out "$CA_KEY" 4096 2>/dev/null
openssl req -x509 -new -key "$CA_KEY" -sha256 -days "$CA_DAYS" \
  -out "$CA_CRT" \
  -subj "/CN=Claude Desktop Gateway Local CA/O=Claude Desktop Gateway" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -addext "subjectKeyIdentifier=hash"

echo "==> Создаю ключ и CSR сервера (CN=127.0.0.1)"
openssl genrsa -out "$SRV_KEY" 2048 2>/dev/null
openssl req -new -key "$SRV_KEY" -out "$SRV_CSR" \
  -subj "/CN=127.0.0.1/O=Claude Desktop Gateway"

echo "==> Подписываю серверный сертификат CA (SAN: IP:127.0.0.1, DNS:localhost, $SRV_DAYS дней)"
openssl x509 -req -in "$SRV_CSR" -CA "$CA_CRT" -CAkey "$CA_KEY" -CAcreateserial \
  -out "$SRV_CRT" -days "$SRV_DAYS" -sha256 -extfile "$SRV_EXT"

mv "$SRV_CSR" "$HOME/.Trash/claude-gateway-server.csr.$(date +%Y%m%d%H%M%S)" 2>/dev/null || true
chmod 600 "$CA_KEY" "$SRV_KEY" "$CA_CRT" "$SRV_CRT"

echo
echo "==> Проверка сертификата:"
openssl x509 -in "$SRV_CRT" -noout -subject -issuer -dates
openssl x509 -in "$SRV_CRT" -noout -text | grep -A1 "Subject Alternative Name" | tail -1 | sed 's/^ */    SAN:/'
echo -n "    Подпись CA: "
openssl verify -CAfile "$CA_CRT" "$SRV_CRT"

echo
echo "Готово. Файлы:"
echo "  $CA_CRT    — корневой CA (вот его нужно сделать доверенным)"
echo "  $CA_KEY    — приватный ключ CA (никуда не отдавать)"
echo "  $SRV_CRT / $SRV_KEY — серверный сертификат/ключ для gateway.py"

echo
echo "--------------------------------------------------------------------"
echo "Следующий шаг — доверие сертификата для ТЕКУЩЕГО пользователя (без sudo)."
echo "Выполняется после явного согласия владельца машины; macOS может показать"
echo "системное окно ввода пароля пользователя:"
echo
echo "  security add-trusted-cert -r trustRoot -k \"\$HOME/Library/Keychains/login.keychain-db\" \"$(pwd)/$CA_CRT\""
echo
echo "Закрытый ключ CA ($CA_KEY) остаётся только на этом Mac и никуда не передаётся."
echo "--------------------------------------------------------------------"
