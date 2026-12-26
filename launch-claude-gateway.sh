#!/bin/bash
# Запуск отдельного профиля Claude Desktop для шлюза Claude-Gateway.
# Использует штатную переменную приложения CLAUDE_USER_DATA_DIR: окно работает
# в собственной папке профиля и не перезаписывает настройки обычного Claude.
# Вывод приложения перенаправлен в файл — ошибка EPIPE при закрытии терминала исключена.
set -euo pipefail

PROFILE_DIR="${CGW_PROFILE_DIR:-$HOME/Library/Application Support/Claude-Gateway}"
APP_BIN="/Applications/Claude.app/Contents/MacOS/Claude"

if [ ! -x "$APP_BIN" ]; then
  echo "Не найден /Applications/Claude.app — установите Claude Desktop." >&2
  exit 1
fi

mkdir -p "$PROFILE_DIR"
/usr/bin/nohup /usr/bin/env CLAUDE_USER_DATA_DIR="$PROFILE_DIR" "$APP_BIN" >> "$PROFILE_DIR/stdout.log" 2>&1 &
PID=$!
echo "Claude-Gateway запущен (pid $PID), профиль: $PROFILE_DIR"
echo "Лог приложения: $PROFILE_DIR/logs" 2>/dev/null || true
