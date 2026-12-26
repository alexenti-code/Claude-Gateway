#!/bin/bash
# Установка публичного шлюза Claude-Gateway (Claude Desktop 3P на моделях RouterAI) на macOS.
# Запуск ИИ-агентом или пользователем:
#   bash install.sh              — всё, кроме изменения доверия сертификату (оно отдельно)
#   bash install.sh --trust-ca   — то же самое + доверие локальному сертификату CA текущего пользователя
# Доверие CA добавляется только для текущего пользователя (login.keychain), без sudo.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST_DIR="${CGW_INSTALL_DIR:-$HOME/Claude-Gateway}"
PROFILE_DIR="${CGW_PROFILE_DIR:-$HOME/Library/Application Support/Claude-Gateway}"
PORT="${CGW_PORT:-8453}"
LABEL="${CGW_LABEL:-com.claude-gateway.public}"
KEYCHAIN_DB="${CGW_KEYCHAIN_DB:-$HOME/Library/Keychains/login.keychain-db}"
TOKEN_TAG="${CGW_TOKEN_KEYCHAIN_TAG:-claude-gateway/local-token}"
PROVIDER_TAG="${CGW_PROVIDER_KEY_TAG:-claude-gateway/routerai-key}"
TRUST_CA=0
SKIP_LAUNCHD="${CGW_SKIP_LAUNCHD:-0}"

for arg in "$@"; do
  case "$arg" in
    --trust-ca) TRUST_CA=1 ;;
    --no-trust-ca) TRUST_CA=0 ;;
    -h|--help)
      sed -n '1,8p' "$0"; exit 0 ;;
    *) echo "Неизвестный аргумент: $arg" >&2; exit 2 ;;
  esac
done

PYTHON_BIN="/usr/bin/python3"
echo "== Claude-Gateway: установка =="

if [ ! -x "$PYTHON_BIN" ]; then
  echo "Не найден /usr/bin/python3 — установите Command Line Tools: xcode-select --install" >&2
  exit 1
fi
if ! command -v openssl >/dev/null 2>&1; then
  echo "Не найден openssl — нужен для выпуска локального сертификата." >&2
  exit 1
fi

# 1. Проверка ключа провайдера в Связке (в тестовом режиме можно передать файл своей Связки через CGW_KEYCHAIN_DB).
if /usr/bin/security find-generic-password -s "$PROVIDER_TAG" "$KEYCHAIN_DB" >/dev/null 2>&1; then
  echo "Ключ провайдера: найден в Связке ключей ($PROVIDER_TAG)."
else
  echo "Ключ провайдера не найден в Связке ключей по тегу $PROVIDER_TAG." >&2
  echo "Пользователь должен положить его сам командой (скрытый ввод):" >&2
  echo "  read -s -p \"Вставьте ключ RouterAI и нажмите Enter: \" K; echo; /usr/bin/security add-generic-password -U -a \"routerai\" -s \"$PROVIDER_TAG\" -w \"\$K\" \"$KEYCHAIN_DB\"; unset K" >&2
  exit 1
fi

# 2. Локальный токен шлюза — в Связке ключей (не в файле и не в plist).
if /usr/bin/security find-generic-password -s "$TOKEN_TAG" "$KEYCHAIN_DB" >/dev/null 2>&1; then
  echo "Локальный токен шлюза: использую существующий из Связки ($TOKEN_TAG)."
else
  TOK="$($PYTHON_BIN -c 'import secrets; print(secrets.token_urlsafe(32))')"
  /usr/bin/security add-generic-password -U -A -a "$USER" -s "$TOKEN_TAG" -w "$TOK" "$KEYCHAIN_DB"
  unset TOK
  echo "Локальный токен шлюза: создан и записан в Связку ($TOKEN_TAG)."
fi

# 3. Файлы шлюза в каталог установки.
mkdir -p "$DEST_DIR" "$PROFILE_DIR"
if [ "$SRC_DIR" != "$DEST_DIR" ]; then
  cp "$SRC_DIR/gateway.py" "$SRC_DIR/install.py" "$SRC_DIR/gen_cert.sh" \
     "$SRC_DIR/launch-claude-gateway.sh" "$SRC_DIR/update.sh" "$SRC_DIR/uninstall.sh" "$DEST_DIR/"
  # Стартовые списки кладутся только если у пользователя их ещё нет (обновление их не затирает).
  [ -f "$DEST_DIR/models.json" ] || cp "$SRC_DIR/models.json" "$DEST_DIR/models.json"
  [ -f "$DEST_DIR/aliases.json" ] || cp "$SRC_DIR/aliases.json" "$DEST_DIR/aliases.json"
fi
chmod 755 "$DEST_DIR/gateway.py" "$DEST_DIR/install.py" "$DEST_DIR/gen_cert.sh" \
          "$DEST_DIR/launch-claude-gateway.sh" "$DEST_DIR/update.sh" "$DEST_DIR/uninstall.sh"

# 4. Локальные сертификаты HTTPS.
(cd "$DEST_DIR" && bash ./gen_cert.sh)

# 5. Доверие сертификату — только по явному флагу --trust-ca после согласия человека.
if [ "$TRUST_CA" -eq 1 ]; then
  echo "Добавляю доверие локальному сертификату CA для текущего пользователя (может открыться окно пароля macOS)..."
  /usr/bin/security add-trusted-cert -r trustRoot -k "$KEYCHAIN_DB" "$DEST_DIR/certs/ca.crt"
  echo "Доверие сертификату добавлено в текущую пользовательскую Связку."
else
  echo "Доверие сертификату в Связке не менялось (флаг --trust-ca не передан)."
fi

# 6. Конфиг отдельного профиля Claude-Gateway.
export CGW_KEYCHAIN_DB="$KEYCHAIN_DB"
export CGW_PROFILE_DIR="$PROFILE_DIR"
export CGW_GATEWAY_BASE_URL="https://127.0.0.1:${PORT}"
export CGW_TOKEN_KEYCHAIN_TAG="$TOKEN_TAG"
export CGW_PROVIDER_KEY_TAG="$PROVIDER_TAG"
"$PYTHON_BIN" "$DEST_DIR/install.py" --create-if-missing \
  --config "$PROFILE_DIR/claude_desktop_config.json" \
  --library-dir "$PROFILE_DIR/configLibrary" \
  --state "$DEST_DIR/install_state.json"

# 7. Фоновая служба шлюза (LaunchAgent), без секретов в plist.
if [ "$SKIP_LAUNCHD" -ne 1 ]; then
  mkdir -p "$HOME/Library/LaunchAgents"
  PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>${DEST_DIR}/gateway.py</string>
    <string>--port</string><string>${PORT}</string>
  </array>
  <key>WorkingDirectory</key><string>${DEST_DIR}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>CGW_PROVIDER_KEY_TAG</key><string>${PROVIDER_TAG}</string>
    <key>CGW_TOKEN_KEYCHAIN_TAG</key><string>${TOKEN_TAG}</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>${DEST_DIR}/launchd.out.log</string>
  <key>StandardErrorPath</key><string>${DEST_DIR}/launchd.err.log</string>
</dict>
</plist>
EOF
  UID_NUM="$(id -u)"
  /bin/launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
  /bin/launchctl bootstrap "gui/${UID_NUM}" "$PLIST"

  sleep 2
  HEALTH="$(curl -s --max-time 5 --cacert "$DEST_DIR/certs/ca.crt" "https://127.0.0.1:${PORT}/health" || true)"
  echo "Проверка шлюза: ${HEALTH:-нет ответа}"
  case "$HEALTH" in
    *'"ok": true'*|*'"ok":true'*) ;;
    *) echo "Шлюз не прошёл проверку /health — смотрите $DEST_DIR/gateway.log и $DEST_DIR/launchd.err.log" >&2; exit 1 ;;
  esac
fi

cat <<EOF

Шлюз Claude-Gateway установлен на https://127.0.0.1:${PORT}.
Профиль Claude Desktop: ${PROFILE_DIR}
Стартовая модель: DeepSeek v4.1 Flash (через шлюз).

Запуск окна Claude-Gateway (безопасно, без ошибки EPIPE):
  bash ${DEST_DIR}/launch-claude-gateway.sh
EOF
