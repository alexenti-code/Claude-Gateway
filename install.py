#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Включение/выключение шлюза в конфиге Claude Desktop (режим 3p).

Файл: ~/Library/Application Support/Claude-Gateway/claude_desktop_config.json (отдельный профиль шлюза)

Что делает обычный запуск:
  * делает резервную копию существующего claude_desktop_config.json (если файл уже был);
  * СОХРАНЯЕТ всё существующее содержимое (mcpServers, preferences, coworkUserFilesPath, ...);
  * добавляет/обновляет только ключи шлюза:
        deploymentMode                    (ставится, только если ключа нет)
        inferenceProvider                 = "gateway"
        inferenceGatewayBaseUrl           = "https://127.0.0.1:8443"
        inferenceGatewayApiKey            = <локальный токен>
        inferenceGatewayAuthScheme        = "x-api-key"
        inferenceModels                   = [{"name": ..., "labelOverride": ...}] из models.json
  * создаёт/обновляет запись configLibrary (managed config приложения, 3p):
        <library>/_meta.json              = {"appliedId": <uuid>, "entries": [{"id": <uuid>, "name": "Default"}]}
        <library>/<uuid>.json             = те же inference-ключи, БЕЗ deploymentMode
                                            (deploymentMode в записи библиотеки приложение
                                            отвергает: "not a recognized configuration key")

Режимы:
  --dry-run     напечатать итоговый JSON (конфиг + запись библиотеки) и ничего не писать
  --uninstall   убрать только добавленные ключи (бывшие до нас значения восстановить)

Чего этот скрипт НЕ делает (по требованиям задачи):
  * не запускает sudo;
  * не перезапускает Claude;
  * не трогает второй профиль ~/Library/Application Support/Claude (режим 1p).

Секреты: локальный токен шлюза хранится в Связке ключей macOS (по тегу TOKEN_KEYCHAIN_TAG),
резервно в .gateway_token (chmod 600). В сводку значение не печатается, а в --dry-run
маскируется, если явно не задан --show-secrets.
"""

import argparse
import datetime
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import uuid

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PROFILE_DIR = os.path.expanduser(os.environ.get("CGW_PROFILE_DIR", "~/Library/Application Support/Claude-Gateway"))
DEFAULT_CONFIG_PATH = os.path.join(DEFAULT_PROFILE_DIR, "claude_desktop_config.json")
DEFAULT_LIBRARY_DIR = os.path.join(DEFAULT_PROFILE_DIR, "configLibrary")
DEFAULT_STATE_PATH = os.path.join(BASE_DIR, "install_state.json")
DEFAULT_TOKEN_PATH = os.path.join(BASE_DIR, ".gateway_token")
TOKEN_KEYCHAIN_TAG = os.environ.get("CGW_TOKEN_KEYCHAIN_TAG", "claude-gateway/local-token")
KEYCHAIN_DB = (os.environ.get("CGW_KEYCHAIN_DB") or "").strip()
MODELS_PATH = os.path.join(BASE_DIR, "models.json")
ALIASES_PATH = os.path.join(BASE_DIR, "aliases.json")

GATEWAY_BASE_URL = os.environ.get("CGW_GATEWAY_BASE_URL", "https://127.0.0.1:8453")
AUTH_SCHEME = "x-api-key"

# Ключи, которые мы добавляем/обновляем. deploymentMode ставится отдельно и только если его нет.
GATEWAY_KEYS = [
    "inferenceProvider",
    "inferenceGatewayBaseUrl",
    "inferenceGatewayApiKey",
    "inferenceGatewayAuthScheme",
    "inferenceModels",
]

# Настоящий фильтр клиента (реверс из app.asar, функция bo()):
#   имя отвергается, если похоже на чужого вендора,
#   и принимается, если содержит claude / семейство / anthropic.
VENDOR_RE = re.compile(
    r"ark-code|astron|command-r|deepseek|doubao|gemini|gemma|glm|gpt|grok|hermes|hy3|"
    r"kimi|lfm|llama|longcat|mimo|minimax|mistral|mixtral|moonshot|nemotron|openai|"
    r"phi-|qianfan|qwen|tc-code|yi-|stepfun|step-3|seed-|bytedance|hunyuan|granite|"
    r"nova-|devstral|ministral|ernie|codex|arcee|trinity|abab|jamba|arctic|solar|"
    r"mercury|zamba|kat-coder|dpsk"
)
FAMILY_RE = re.compile(r"^(sonnet|opus|haiku|fable|mythos)(-[\d.]+)?$")
CLAUDE_MARKERS = ("claude", "sonnet", "opus", "haiku", "fable", "mythos", "anthropic")


def passes_client_filter(name):
    """Прошло бы это имя клиентский фильтр? (та же логика, что в приложении)"""
    low = name.lower()
    if VENDOR_RE.search(low):
        return False
    return bool(FAMILY_RE.match(low)) or any(m in low for m in CLAUDE_MARKERS)


# Оставлено для совместимости с прежними проверками.
CLIENT_MODEL_RE = re.compile(r"^claude-[a-z0-9]+-\d+(?:-\d+)?$")


def load_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def load_models():
    data = load_json(MODELS_PATH)
    models = data.get("list") if isinstance(data, dict) else None
    if not isinstance(models, list) or not models:
        raise SystemExit("models.json: ожидался объект {\"list\": [...]} с непустым списком")

    aliases = {}
    if os.path.exists(ALIASES_PATH):
        aliases = load_json(ALIASES_PATH)

    for entry in models:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise SystemExit("models.json: каждый элемент должен быть объектом с полем name")
        name = entry["name"]
        if not passes_client_filter(name):
            raise SystemExit(
                "models.json: имя %r не пройдёт клиентский фильтр приложения "
                "(вендорное или без клауд-маркера) — Claude его выкинет" % name
            )
        if aliases and name not in aliases:
            print("ПРЕДУПРЕЖДЕНИЕ: %r отсутствует в aliases.json — провайдер получит имя как есть" % name, file=sys.stderr)
    return models


def _kc_target(cmd):
    if KEYCHAIN_DB:
        cmd = list(cmd) + [KEYCHAIN_DB]
    return cmd


def read_keychain_secret(tag):
    try:
        res = subprocess.run(
            _kc_target(["/usr/bin/security", "find-generic-password", "-s", tag, "-w"]),
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def write_keychain_secret(tag, value):
    # Если значение уже лежит в Связке с тем же значением — не вызываем повторную запись:
    # обновление (-U) существующего объекта вызывает системное окно подтверждения macOS.
    if read_keychain_secret(tag) == value:
        return True
    try:
        res = subprocess.run(
            _kc_target(["/usr/bin/security", "add-generic-password", "-U",
                        "-a", os.environ.get("USER") or "user", "-s", tag, "-w", value]),
            capture_output=True, text=True, timeout=10,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def resolve_token(args):
    """Приоритет: --token, env GATEWAY_LOCAL_TOKEN, Связка ключей, файл .gateway_token."""
    if args.token:
        return args.token.strip()
    env_token = (os.environ.get("GATEWAY_LOCAL_TOKEN") or "").strip()
    if env_token:
        return env_token
    kc_token = read_keychain_secret(TOKEN_KEYCHAIN_TAG)
    if kc_token:
        return kc_token
    if os.path.exists(DEFAULT_TOKEN_PATH):
        with open(DEFAULT_TOKEN_PATH, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
        if token:
            return token
    return ""


def generate_token():
    return "cdg_" + secrets.token_urlsafe(32)


def persist_token(token, args):
    if write_keychain_secret(TOKEN_KEYCHAIN_TAG, token):
        return "связка ключей (тег %s)" % TOKEN_KEYCHAIN_TAG
    fd = os.open(DEFAULT_TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    os.chmod(DEFAULT_TOKEN_PATH, 0o600)
    return DEFAULT_TOKEN_PATH


def mask(token):
    if not token:
        return "(пусто)"
    if len(token) <= 8:
        return "***"
    return token[:6] + "..." + token[-4:]


def build_inference_models(models):
    """
    inferenceModels для приложения: массив [{"name": <str>, "labelOverride": <str>}].

    name — служебный id (обязан выглядеть клаудовским), labelOverride —
    то, что показывается в списке. Схема приложения (ZMe/Xje) принимает оба поля.

    Форма именно массив: в 2.x и 3.x схема объявлена как `list: Hn([...])`,
    объект {"list": [...]} она отвергает (`expected array, got object`).
    Без валидного админ-списка приложение не получает labelOverride и берёт
    подпись из вшитого каталога (server.name) — модели показываются как
    «Opus 5» вместо заданных имён.
    """
    out = []
    for entry in models:
        row = {"name": entry["name"]}
        label = entry.get("labelOverride") or entry.get("display_name")
        if isinstance(label, str) and label:
            row["labelOverride"] = label
        out.append(row)
    return out


def is_valid_inference_models(value):
    """Та же проверка формы, что делает приложение: массив элементов со строковым name."""
    if not isinstance(value, list) or not value:
        return False
    entries = value
    allowed = {"name", "labelOverride"}
    for entry in entries:
        if not isinstance(entry, dict) or not set(entry) <= allowed or "name" not in entry:
            return False
        if not isinstance(entry["name"], str) or not entry["name"]:
            return False
        if "labelOverride" in entry and not isinstance(entry["labelOverride"], str):
            return False
    return True


def make_desired_keys(token, models):
    return {
        "inferenceProvider": "gateway",
        "inferenceGatewayBaseUrl": GATEWAY_BASE_URL,
        "inferenceGatewayApiKey": token,
        "inferenceGatewayAuthScheme": AUTH_SCHEME,
        "inferenceModels": build_inference_models(models),
    }


def plan_library_record(library_dir, keys):
    """
    Рассчитать содержимое configLibrary (ничего не записывая).

    Возвращает (meta, record_path, record):
      * meta   — {"appliedId": <uuid>, "entries": [{"id": <uuid>, "name": "Default"}]};
                 если _meta.json уже есть и валиден, appliedId переиспользуется;
      * record — inference-ключи шлюза БЕЗ deploymentMode; посторонние ключи
                 существующей записи сохраняются.
    """
    meta_path = os.path.join(library_dir, "_meta.json")
    meta = None
    if os.path.exists(meta_path):
        try:
            data = load_json(meta_path)
        except Exception as exc:  # noqa: BLE001
            print("ПРЕДУПРЕЖДЕНИЕ: не удалось прочитать %s (%s) — будет создан новый id"
                  % (meta_path, exc), file=sys.stderr)
            data = None
        if isinstance(data, dict) and isinstance(data.get("appliedId"), str) and data["appliedId"]:
            meta = dict(data)

    if meta is None:
        record_id = str(uuid.uuid4())
        meta = {"appliedId": record_id, "entries": [{"id": record_id, "name": "Default"}]}
    else:
        record_id = meta["appliedId"]
        entries = meta.get("entries")
        if not isinstance(entries, list):
            entries = []
        if not any(isinstance(e, dict) and e.get("id") == record_id for e in entries):
            entries = [{"id": record_id, "name": "Default"}] + entries
        meta["entries"] = entries

    record_path = os.path.join(library_dir, record_id + ".json")
    record = {}
    if os.path.exists(record_path):
        try:
            existing = load_json(record_path)
            if isinstance(existing, dict):
                record = dict(existing)
        except Exception:  # noqa: BLE001
            record = {}
    # deploymentMode в записи библиотеки приложение не признаёт — убираем даже наследие старых версий.
    record.pop("deploymentMode", None)
    record.update(keys)
    return meta, record_path, record


def write_library_record(library_dir, meta, record_path, record):
    os.makedirs(library_dir, exist_ok=True)
    write_json_atomic(record_path, record)
    write_json_atomic(os.path.join(library_dir, "_meta.json"), meta)


def make_backup(config_path):
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = "%s.bak-before-gateway-%s" % (config_path, stamp)
    # Защита от коллизии: два запуска в одну секунду не должны перезаписать бэкап друг друга.
    counter = 1
    while os.path.exists(backup_path):
        backup_path = "%s.bak-before-gateway-%s-%d" % (config_path, stamp, counter)
        counter += 1
    shutil.copy2(config_path, backup_path)
    return backup_path


def write_json_atomic(path, data):
    tmp_path = path + ".tmp-gateway"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp_path, path)


def load_state(args):
    if os.path.exists(args.state):
        try:
            state = load_json(args.state)
            if isinstance(state, dict):
                return state
        except Exception as exc:  # noqa: BLE001
            raise SystemExit("не удалось прочитать %s: %s" % (args.state, exc))
    return {}


def save_state(args, state):
    write_json_atomic(args.state, state)


# ---------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------


def cmd_install(args, config_path, models, token, state, library_dir):
    if not os.path.exists(config_path) and not getattr(args, "create_if_missing", False):
        raise SystemExit(
            "не найден %s (для первой установки передайте --create-if-missing)" % config_path
        )

    current = load_json(config_path) if os.path.exists(config_path) else {}
    if not isinstance(current, dict):
        raise SystemExit("%s: ожидался JSON-объект верхнего уровня" % config_path)

    library_keys = make_desired_keys(token, models)   # запись библиотеки — без deploymentMode
    desired = dict(library_keys)
    desired["deploymentMode"] = "3p"

    new_config = dict(current)

    # Фиксируем исходные значения ТОЛЬКО при первом применении,
    # чтобы --uninstall вернул ровно то, что было до шлюза.
    recorded = state.setdefault("keys", {})
    for key in desired:
        if key not in recorded:
            existed = key in current
            recorded[key] = {
                "existed_before": existed,
                "previous_value": current.get(key) if existed else None,
            }
    state["config_path"] = config_path
    state["applied_at"] = datetime.datetime.now().isoformat(timespec="seconds")

    changes = []
    for key, value in desired.items():
        old = current.get(key)
        new_config[key] = value
        if old is None and key not in current:
            changes.append("+ %s" % key)
        elif old != value:
            changes.append("~ %s" % key)
        else:
            changes.append("= %s (без изменений)" % key)

    meta, record_path, record = plan_library_record(library_dir, library_keys)
    library = {"meta": meta, "record_path": record_path, "record": record, "written": False}

    if args.dry_run:
        return new_config, changes, None, library

    backup_path = make_backup(config_path) if os.path.exists(config_path) else None
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    write_json_atomic(config_path, new_config)
    os.chmod(config_path, 0o600)
    write_library_record(library_dir, meta, record_path, record)
    library["written"] = True
    save_state(args, state)
    return new_config, changes, backup_path, library


# ---------------------------------------------------------------------------
# uninstall
# ---------------------------------------------------------------------------


def cmd_uninstall(args, config_path, state):
    if not os.path.exists(config_path):
        raise SystemExit("не найден %s" % config_path)

    current = load_json(config_path)
    if not isinstance(current, dict):
        raise SystemExit("%s: ожидался JSON-объект верхнего уровня" % config_path)

    recorded = state.get("keys") or {}
    if not recorded:
        raise SystemExit(
            "нет %s (журнала установки) — неизвестно, что именно добавлял шлюз.\n"
            "Самый надёжный путь: восстановить конфиг из бэкапа claude_desktop_config.json.bak-before-gateway-*"
            % args.state
        )

    new_config = dict(current)
    changes = []
    for key, meta in recorded.items():
        if meta.get("existed_before"):
            if key in new_config:
                new_config[key] = meta.get("previous_value")
                changes.append("~ %s (восстановлено прежнее значение)" % key)
        else:
            if key in new_config:
                del new_config[key]
                changes.append("- %s" % key)

    if args.dry_run:
        return new_config, changes, None, None

    backup_path = make_backup(config_path)
    write_json_atomic(config_path, new_config)
    os.chmod(config_path, 0o600)
    if os.path.exists(args.state):
        trash = os.path.expanduser("~/.Trash")
        dest = os.path.join(trash, "install_state.%s.json" % datetime.datetime.now().strftime("%Y%m%d%H%M%S"))
        try:
            shutil.move(args.state, dest)
        except OSError:
            pass
    return new_config, changes, backup_path, None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description="Прописать локальный шлюз в конфиг Claude Desktop (3p) — с бэкапом и без sudo."
    )
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH,
                        help="путь к claude_desktop_config.json (по умолчанию профиль Claude-Gateway)")
    parser.add_argument("--library-dir", default=DEFAULT_LIBRARY_DIR,
                        help="папка configLibrary профиля Claude-Gateway (_meta.json + <uuid>.json)")
    parser.add_argument("--state", default=DEFAULT_STATE_PATH,
                        help="журнал установки (нужен для --uninstall)")
    parser.add_argument("--token", default=None, help="локальный токен шлюза (иначе env/.gateway_token/новый)")
    parser.add_argument("--dry-run", action="store_true", help="напечатать итоговый JSON (токен скрыт) и ничего не писать")
    parser.add_argument("--show-secrets", action="store_true", help="в режиме --dry-run показать токен явно")
    parser.add_argument("--create-if-missing", action="store_true",
                        help="создать claude_desktop_config.json, если он ещё не существует")
    parser.add_argument("--uninstall", action="store_true", help="убрать только ключи шлюза")
    return parser


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    models = load_models()

    config_path = os.path.expanduser(args.config)
    library_dir = os.path.expanduser(args.library_dir)
    state = load_state(args)

    if args.uninstall:
        new_config, changes, backup_path, library = cmd_uninstall(args, config_path, state)
        mode = "UNINSTALL"
        token_for_summary = None
    else:
        token = resolve_token(args)
        generated = False
        if not token:
            token = generate_token()
            generated = True
        new_config, changes, backup_path, library = cmd_install(
            args, config_path, models, token, state, library_dir)
        mode = "INSTALL"
        token_for_summary = token
        if not args.dry_run:
            saved_to = persist_token(token, args)
            if saved_to:
                print("Токен сохранён: %s" % saved_to)
        else:
            print("ВНИМАНИЕ (--dry-run): ничего не сохранено на диск.")

    if args.dry_run:
        show_config = dict(new_config)
        if "inferenceGatewayApiKey" in show_config and not args.show_secrets:
            show_config["inferenceGatewayApiKey"] = "<скрыто>"
        print(json.dumps(show_config, ensure_ascii=False, indent=2))
        print()
        if library:
            print("Запись configLibrary (%s):" % library["record_path"])
            show_rec = dict(library["record"])
            if "inferenceGatewayApiKey" in show_rec and not args.show_secrets:
                show_rec["inferenceGatewayApiKey"] = "<скрыто>"
            print(json.dumps(show_rec, ensure_ascii=False, indent=2))
            print()
        print("--dry-run: файлы НЕ изменены, токен %s." % ("скрыт" if not args.show_secrets else "показан по --show-secrets"))
        print("Изменения: " + (", ".join(changes) if changes else "нет"))
        return 0

    print("[%s] %s" % (mode, config_path))
    if backup_path:
        print("Бэкап: %s" % backup_path)
    for change in changes:
        print("  " + change)
    if library and library["written"]:
        print("Запись configLibrary: %s (+ _meta.json)" % library["record_path"])
    if token_for_summary:
        print("Локальный токен: %s (полное значение не печатается)" % mask(token_for_summary))
    if mode == "INSTALL":
        print("Служба шлюза и Claude Desktop берут локальный токен из Связки ключей/конфига автоматически.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
