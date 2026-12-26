#!/bin/bash
# Обновление публичного шлюза Claude-Gateway до последней версии из GitHub.
# Ваши модели, алиасы, ключи и профиль Claude при обновлении не сбрасываются.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if git -C "$SCRIPT_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "== Скачиваю свежую версию из GitHub =="
  git -C "$SCRIPT_DIR" pull --ff-only
else
  cat <<EOF
Этот файл лежит вне git-репозитория. Обновите через клонирование в отдельную папку:
  git clone https://github.com/alexenti-code/Claude-Gateway.git ~/Claude-Gateway-repo
  bash ~/Claude-Gateway-repo/install.sh
Ваши models.json, aliases.json, ключи в Связке и профиль Claude сохранятся.
EOF
  exit 1
fi

echo "== Обновляю установленный шлюз и перезапускаю службу =="
exec bash "$SCRIPT_DIR/install.sh" "$@"
