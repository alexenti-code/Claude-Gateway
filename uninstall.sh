#!/bin/bash
# Удаление шлюза Claude-Gateway.
# По умолчанию: останавливает службу, откатывает ключи шлюза в нашем профиле Claude-Gateway
# и перекладывает файлы шлюза в Корзину. История чатов в профиле, доверие сертификату и
# ключи в Связке ключей сохраняются (можно снять отдельными флагами по согласию человека).
# Флаги:
#   --remove-ca-trust  — удалить из пользовательской Связки именно этот сертификат CA (по отпечатку SHA-1)
#   --purge-keys       — удалить из Связки ключ провайдера и локальный токен этого шлюза
#   --remove-profile   — перенести папку профиля Claude-Gateway в Корзину (вместе с историей)
set -euo pipefail

INSTALL_DIR="${CGW_INSTALL_DIR:-$HOME/Claude-Gateway}"
PROFILE_DIR="${CGW_PROFILE_DIR:-$HOME/Library/Application Support/Claude-Gateway}"
LABEL="${CGW_LABEL:-com.claude-gateway.public}"
KEYCHAIN_DB="${CGW_KEYCHAIN_DB:-$HOME/Library/Keychains/login.keychain-db}"
TOKEN_TAG="${CGW_TOKEN_KEYCHAIN_TAG:-claude-gateway/local-token}"
PROVIDER_TAG="${CGW_PROVIDER_KEY_TAG:-claude-gateway/routerai-key}"

REMOVE_CA=0; PURGE_KEYS=0; REMOVE_PROFILE=0
for arg in "$@"; do
  case "$arg" in
    --remove-ca-trust) REMOVE_CA=1 ;;
    --purge-keys) PURGE_KEYS=1 ;;
    --remove-profile) REMOVE_PROFILE=1 ;;
    *) echo "Неизвестный аргумент: $arg" >&2; exit 2 ;;
  esac
done

UID_NUM="$(id -u)"
/bin/launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true

if [ -f "$INSTALL_DIR/install.py" ] && [ -f "$INSTALL_DIR/install_state.json" ]; then
  /usr/bin/python3 "$INSTALL_DIR/install.py" --uninstall \
    --config "$PROFILE_DIR/claude_desktop_config.json" \
    --library-dir "$PROFILE_DIR/configLibrary" \
    --state "$INSTALL_DIR/install_state.json" || true
fi

if [ "$REMOVE_CA" -eq 1 ] && [ -f "$INSTALL_DIR/certs/ca.crt" ]; then
  SHA1="$(openssl x509 -in "$INSTALL_DIR/certs/ca.crt" -noout -fingerprint -sha1 | cut -d= -f2 | tr -d ':')"
  if [ -n "$SHA1" ]; then
    /usr/bin/security delete-certificate -Z "$SHA1" "$KEYCHAIN_DB" || true
    echo "Сертификат CA шлюза (SHA-1 $SHA1) удалён из пользовательской Связки."
  fi
fi

if [ "$PURGE_KEYS" -eq 1 ]; then
  /usr/bin/security delete-generic-password -s "$TOKEN_TAG" "$KEYCHAIN_DB" >/dev/null 2>&1 || true
  /usr/bin/security delete-generic-password -s "$PROVIDER_TAG" "$KEYCHAIN_DB" >/dev/null 2>&1 || true
  echo "Токен и ключ провайдера этого шлюза удалены из Связки."
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
move_to_trash() {
  for p in "$@"; do
    if [ -e "$p" ]; then
      dest="$HOME/.Trash/$(basename "$p")-${STAMP}"
      mv "$p" "$dest" && echo "В Корзину: $p"
    fi
  done
}

move_to_trash "$HOME/Library/LaunchAgents/${LABEL}.plist" "$INSTALL_DIR"
if [ "$REMOVE_PROFILE" -eq 1 ]; then
  move_to_trash "$PROFILE_DIR"
fi

cat <<EOF

Готово. Служба остановлена, файлы шлюза перенесены в Корзину.
Обычный Claude (профиль ~/Library/Application Support/Claude) и профиль Claude-3p не тронуты.
Папка профиля Claude-Gateway сохранена в $PROFILE_DIR (история чатов на месте).
EOF
