#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Локальный шлюз-адаптер Anthropic Messages API с гибридным роутингом.

Claude Desktop в режиме 3P (deploymentMode="3p", inferenceProvider="gateway")
говорит по протоколу Anthropic Messages:
    POST {baseUrl}/v1/messages
    POST {baseUrl}/v1/messages/count_tokens
и при старте опрашивает список моделей:
    GET  {baseUrl}/v1/models      (одна страница, без nextCursor; data — массив)

Шлюз подменяет публичное имя модели ("claude-opus-5") на реальный id провайдера
и дальше выбирает путь по этому реальному id:

  * [anthropic] — реальный id начинается с префикса из "_anthropic_prefixes"
    (по умолчанию "anthropic/"): запрос уходит сквозняком (пасс-тру) на нативный
    Anthropic-эндпоинт провайдера POST {UPSTREAM_BASE_URL}/messages. Меняется
    только поле model; system/tools/tool_choice/thinking/cache_control и поток SSE
    (включая строки-комментарии ":") пробрасываются как есть.
  * [openai] — все остальные id: запрос транслируется в OpenAI Chat Completions
    POST {UPSTREAM_BASE_URL}/chat/completions, ответ (включая SSE-стрим)
    переводится обратно в формат Anthropic. Дополнительно шлюз сам проставляет
    cache_control ("авто-кэш"), потому что провайдер кэширует только блоки
    content с этим полем (проверено замерами).

Зависимости: только стандартная библиотека Python 3 (проверено на 3.9.6,
/usr/bin/python3 из macOS). Ничего доустанавливать не нужно.

Секреты:
  * локальный токен  -> env GATEWAY_LOCAL_TOKEN (пустой = без проверки)
  * ключ провайдера   -> env UPSTREAM_API_KEY, иначе Связка ключей macOS по тегу KEYCHAIN_TAG
Ключи никогда не логируются.
"""

import argparse
import http.client
import http.server
import json
import logging
import os
import queue
import secrets
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse

# ---------------------------------------------------------------------------
# Константы / пути
# ---------------------------------------------------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ALIASES_PATH = os.path.join(BASE_DIR, "aliases.json")
MODELS_PATH = os.path.join(BASE_DIR, "models.json")
ROUTING_PATH = os.path.join(BASE_DIR, "routing.json")
LOG_PATH = os.path.join(BASE_DIR, "gateway.log")
CERTS_DIR = os.path.join(BASE_DIR, "certs")
KEYCHAIN_TAG = os.environ.get("CGW_PROVIDER_KEY_TAG", "claude-gateway/routerai-key")
TOKEN_KEYCHAIN_TAG = os.environ.get("CGW_TOKEN_KEYCHAIN_TAG", "claude-gateway/local-token")
DEFAULT_UPSTREAM_BASE_URL = "https://routerai.ru/api/v1"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("CGW_PORT", "8453"))

PING_INTERVAL_SECONDS = 15.0      # как часто слать SSE-ping при молчании апстрима
CONNECT_TIMEOUT_SECONDS = 30.0    # таймаут подключения к апстриму
READ_TIMEOUT_SECONDS = 120.0      # таймаут чтения не-стримингового ответа
MAX_BODY_BYTES = 64 * 1024 * 1024  # защита от гигантских тел запросов

ANTHROPIC_VERSION_DEFAULT = "2023-06-01"   # если клиент не прислал anthropic-version
DEFAULT_ANTHROPIC_PREFIXES = ("anthropic/",)  # реальные id с таким началом идут пасс-тру
DEFAULT_AUTO_CACHE = True                  # авто-простановка cache_control на OpenAI-пути
DEFAULT_CACHE_MIN_CHARS = 2000             # минимальная длина system-текста для кэш-метки
DEFAULT_REASONING = "on"                   # "on" = канал reasoning работает как есть; "off" отключает его
DEFAULT_REASONING_OFF_PREFIXES = ("deepseek/",)  # префиксы id моделей, у которых отключать reasoning

# Уровень глубины из меню клиента (output_config.effort) -> reasoning_effort провайдера.
# Провайдер принимает low/medium/high; xhigh и max сводятся к high,
# потому что большей градации в OpenAI-формате нет.
EFFORT_TO_REASONING = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "high",
    "max": "high",
}

ROUTE_ANTHROPIC = "anthropic"
ROUTE_OPENAI = "openai"

EPHEMERAL_CACHE_CONTROL = {"type": "ephemeral"}

log = logging.getLogger("gateway")

# ---------------------------------------------------------------------------
# Мелкие утилиты
# ---------------------------------------------------------------------------


def setup_logging(log_file=LOG_PATH, level=logging.INFO):
    """Лог в файл проекта + stderr. Тела запросов и ключи сюда не попадают."""
    log.setLevel(level)
    log.handlers = []
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)

    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    return log


def load_aliases(path=ALIASES_PATH):
    """
    Публичное claude-имя -> реальный id провайдера. Ошибка чтения не фатальна.

    Ключи, начинающиеся с "_" (например "_anthropic_prefixes"), — служебные:
    в карту моделей они не попадают.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        log.warning("aliases: файл не найден (%s) — имена моделей идут как есть", path)
        return {}
    except Exception as exc:  # noqa: BLE001 - шлюз не должен падать из-за карты алиасов
        log.warning("aliases: не удалось прочитать %s: %s", path, exc)
        return {}
    if not isinstance(data, dict):
        log.warning("aliases: ожидался объект {публичное: реальное}, получено %s", type(data).__name__)
        return {}
    return {
        str(k): str(v)
        for k, v in data.items()
        if isinstance(v, str) and not str(k).startswith("_")
    }


def map_model(name, aliases):
    """Публичное имя -> реальный id. Незнакомые имена уходят провайдеру без изменений."""
    if not name:
        return name
    return aliases.get(name, name)


def _read_json_object(path):
    """JSON-объект из файла или None (отсутствие файла — не ошибка, прочие сбои — warning)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001 - конфиг не должен валить шлюз
        log.warning("не удалось прочитать %s: %s", path, exc)
        return None
    if not isinstance(data, dict):
        log.warning("%s: ожидался JSON-объект, получено %s", path, type(data).__name__)
        return None
    return data


def load_public_models(path=MODELS_PATH):
    """
    Публичные id моделей из models.json (поле list) — источник для GET /v1/models.

    Любая проблема с файлом не роняет шлюз и не превращается в 500: приложению
    в любом случае нужен валидный ответ, где data — массив (пустой в худшем случае).
    """
    data = _read_json_object(path)
    if data is None:
        return []
    entries = data.get("list")
    if not isinstance(entries, list):
        log.warning("models: %s: ожидался объект с полем list", path)
        return []
    models = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not (isinstance(name, str) and name):
            continue
        row = {"id": name}
        # display_name — то, что клиент показывает в списке. id остаётся служебным
        # и обязан выглядеть «клодовским» (иначе клиентский фильтр его отбросит).
        display = entry.get("display_name")
        if isinstance(display, str) and display:
            row["display_name"] = display
            # Клиент читает подпись из поля name (f$t/fmn в app.asar), а не из
            # display_name. Без name он строит подпись из id через F0t и показывает
            # claude-opus-5-20261004 вместо человеческого названия.
            row["name"] = display
        label = entry.get("labelOverride")
        if isinstance(label, str) and label:
            row["labelOverride"] = label
        # Размер контекстного окна. Клиент берёт max_input_tokens, а supports_1m
        # включает вариант «1M» (значение >= 1_000_000).
        ctx = entry.get("context_length")
        if isinstance(ctx, int) and ctx > 0:
            row["context_length"] = ctx
        max_in = entry.get("max_input_tokens")
        if isinstance(max_in, int) and max_in > 0:
            row["max_input_tokens"] = max_in
            if max_in >= 1000000:
                row["supports_1m"] = True
        models.append(row)
    return models


def build_models_payload(models, created=None):
    """Тело GET /v1/models в формате OpenAI: {"object": "list", "data": [...]}.

    Дополнительно переносим необязательные поля строки (display_name,
    labelOverride, context_length, max_input_tokens, supports_1m) — клиент
    читает их для отображения имени и размера контекстного окна.
    """
    timestamp = int(time.time()) if created is None else int(created)
    data = []
    for model in models:
        if isinstance(model, str):          # обратная совместимость: просто имя
            data.append({"id": model, "object": "model",
                         "created": timestamp, "owned_by": "gateway"})
            continue
        if not isinstance(model, dict) or not model.get("id"):
            continue
        row = dict(model)
        row.setdefault("object", "model")
        row.setdefault("created", timestamp)
        row.setdefault("owned_by", "gateway")
        data.append(row)
    return {"object": "list", "data": data}


def apply_models_limit(models, limit):
    """Необязательный ?limit=N — обрезка списка. Некорректный или отрицательный limit игнорируем."""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return models
    if value < 0:
        return models
    return models[:value]


def load_anthropic_prefixes(aliases_path=ALIASES_PATH):
    """
    Префиксы реальных id, которые идут по нативному Anthropic-протоколу (пасс-тру).

    Источники по порядку: ключ "_anthropic_prefixes" в aliases.json, затем тот же
    ключ (или "anthropic_prefixes") в routing.json рядом. Ничего не нашлось —
    дефолт ("anthropic/",).
    """
    for path in (aliases_path, os.path.join(os.path.dirname(aliases_path), "routing.json")):
        data = _read_json_object(path)
        if data is None:
            continue
        value = data.get("_anthropic_prefixes")
        if value is None:
            value = data.get("anthropic_prefixes")
        if value is None:
            continue
        if not isinstance(value, list):
            log.warning("%s: _anthropic_prefixes должен быть списком строк — беру значение по умолчанию", path)
            return DEFAULT_ANTHROPIC_PREFIXES
        prefixes = tuple(str(item) for item in value if isinstance(item, str) and item)
        if not prefixes:
            log.warning("%s: _anthropic_prefixes пуст — беру значение по умолчанию", path)
            return DEFAULT_ANTHROPIC_PREFIXES
        return prefixes
    return DEFAULT_ANTHROPIC_PREFIXES


def route_for_model(real_model, prefixes=None):
    """
    Путь обработки по реальному id модели:
      "anthropic" — нативный Anthropic-эндпоинт (пасс-тру, без трансляции);
      "openai"    — трансляция в OpenAI Chat Completions.
    """
    name = (real_model or "").strip()
    for prefix in (prefixes if prefixes is not None else DEFAULT_ANTHROPIC_PREFIXES):
        if prefix and name.startswith(prefix):
            return ROUTE_ANTHROPIC
    return ROUTE_OPENAI


def normalize_on_off(value, default="on"):
    """on/off (а также 1/0, true/false, yes/no) -> "on"/"off"; иначе default."""
    text = str(value or "").strip().lower()
    if text in ("on", "1", "true", "yes", "y"):
        return "on"
    if text in ("off", "0", "false", "no", "n"):
        return "off"
    return default


def env_int(name, default):
    """Целое из env с тихим откатом на default (значение печатается в логе при старте)."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def read_keychain_key(tag=None):
    """Секрет из Связки ключей macOS по тегу tag (по умолчанию ключ провайдера)."""
    tag = tag or KEYCHAIN_TAG
    cmd = ["/usr/bin/security", "find-generic-password", "-s", tag, "-w"]
    kc_db = (os.environ.get("CGW_KEYCHAIN_DB") or "").strip()
    if kc_db:
        cmd.append(kc_db)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("не удалось обратиться к Связке ключей: тег %s: %s" % (tag, exc))
    if result.returncode != 0:
        raise RuntimeError("ключ провайдера не найден в Связке: тег %s" % tag)
    key = result.stdout.strip()
    if not key:
        raise RuntimeError("пустое значение ключа в Связке: тег %s" % tag)
    return key


def read_upstream_config():
    """
    Возвращает (base_url, api_key, source).
    Приоритет: env UPSTREAM_BASE_URL / UPSTREAM_API_KEY, затем ключ из Связки
    ключей macOS по тегу KEYCHAIN_TAG. Базовый URL по умолчанию — DEFAULT_UPSTREAM_BASE_URL.
    """
    base_url = (os.environ.get("UPSTREAM_BASE_URL") or "").strip() or DEFAULT_UPSTREAM_BASE_URL
    api_key = (os.environ.get("UPSTREAM_API_KEY") or "").strip()
    if api_key:
        return base_url, api_key, "env"
    api_key = read_keychain_key()
    return base_url, api_key, "keychain:" + KEYCHAIN_TAG


def resolve_local_token(cli_token=None):
    """Локальный токен шлюза: --token, env GATEWAY_LOCAL_TOKEN, Связка ключей, затем .gateway_token."""
    if cli_token:
        return cli_token.strip()
    env_token = (os.environ.get("GATEWAY_LOCAL_TOKEN") or "").strip()
    if env_token:
        return env_token
    try:
        return read_keychain_key(TOKEN_KEYCHAIN_TAG)
    except Exception:  # noqa: BLE001
        pass
    token_file = os.path.join(BASE_DIR, ".gateway_token")
    if os.path.exists(token_file):
        try:
            with open(token_file, encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            pass
    return ""


def upstream_path_for(base_url):
    """https://host/api/v1 -> /api/v1/chat/completions"""
    parsed = urllib.parse.urlsplit(base_url)
    return (parsed.path or "/").rstrip("/") + "/chat/completions"


def upstream_messages_path_for(base_url):
    """Нативный Anthropic-эндпоинт: https://host/api/v1 -> /api/v1/messages."""
    parsed = urllib.parse.urlsplit(base_url)
    return (parsed.path or "/").rstrip("/") + "/messages"


def open_upstream_connection(base_url, timeout=CONNECT_TIMEOUT_SECONDS):
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme == "https":
        return http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout)
    if parsed.scheme == "http":
        return http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
    raise ValueError("неподдерживаемая схема апстрима: %r" % parsed.scheme)


# ---------------------------------------------------------------------------
# Трансляция запроса: Anthropic Messages -> OpenAI Chat Completions
# ---------------------------------------------------------------------------


def system_to_text(system):
    """system может быть строкой либо массивом блоков [{type:"text",text:...}]."""
    if system is None:
        return ""
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts = []
        for block in system:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
        return "".join(parts)
    return str(system)


def content_to_text(content):
    """Плоское текстовое представление content (для подсчёта токенов / tool_result)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for block in content:
            if isinstance(block, str):
                out.append(block)
            elif isinstance(block, dict):
                btype = block.get("type")
                if btype == "text" and isinstance(block.get("text"), str):
                    out.append(block["text"])
                elif btype == "tool_result":
                    out.append(content_to_text(block.get("content")))
                elif isinstance(block.get("text"), str):
                    out.append(block["text"])
        return "".join(out)
    return str(content)


def image_block_to_openai(block):
    """Anthropic image-блок -> OpenAI image_url (data-url либо обычный URL)."""
    source = block.get("source") or {}
    stype = source.get("type")
    if stype == "base64":
        media_type = source.get("media_type") or "application/octet-stream"
        data = source.get("data") or ""
        if not data:
            return None
        return {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (media_type, data)}}
    if stype == "url" and source.get("url"):
        return {"type": "image_url", "image_url": {"url": source["url"]}}
    return None


def tool_result_to_openai(block):
    """Anthropic tool_result -> OpenAI message role="tool" (в т.ч. картинки на выходе инструмента)."""
    call_id = block.get("tool_use_id") or block.get("id") or ""
    content = block.get("content")
    text = content_to_text(content)
    images = []
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "image":
                part = image_block_to_openai(item)
                if part:
                    images.append(part)
    if images:
        parts = []
        if text:
            parts.append({"type": "text", "text": text})
        parts.extend(images)
        payload = parts
    else:
        payload = text
    return {"role": "tool", "tool_call_id": call_id, "content": payload}


def _finalize_parts(parts):
    """
    Только текстовые части -> одна строка (провайдеры это любят больше), иначе список частей.

    ВАЖНО: часть с cache_control схлопывать нельзя — кэш-метка живёт только внутри
    массива content, в строке она потеряется и кэш не сработает.
    """
    if not parts:
        return ""
    if all(part.get("type") == "text" for part in parts) and not any(
        "cache_control" in part for part in parts
    ):
        return "".join(part.get("text", "") for part in parts)
    return list(parts)  # копия: вызывающий код очищает исходный список (pending)


def anthropic_messages_to_openai(messages):
    """
    messages[] Anthropic -> messages[] OpenAI.

    Особенности:
      * блок tool_use уходит в assistant.tool_calls;
      * блок tool_result разворачивается в отдельное сообщение role="tool"
        (OpenAI требует, чтобы tool-сообщения шли сразу после assistant с tool_calls);
      * thinking/redacted_thinking от клиента не переотправляем.
    """
    out = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role") or "user"
        content = message.get("content")

        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            out.append({"role": role, "content": content_to_text(content)})
            continue

        pending = []       # content-части текущего сообщения
        tool_calls = []    # накопленные tool_use для assistant

        def flush():
            if tool_calls:
                text = _finalize_parts(pending)
                if not isinstance(text, str):
                    text = content_to_text(pending)
                out.append({
                    "role": "assistant",
                    "content": text if text else None,
                    "tool_calls": list(tool_calls),
                })
                del tool_calls[:]
                del pending[:]
            elif pending:
                out.append({"role": role, "content": _finalize_parts(pending)})
                del pending[:]

        for block in content:
            if isinstance(block, str):
                pending.append({"type": "text", "text": block})
                continue
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                part = {"type": "text", "text": str(block.get("text") or "")}
                if "cache_control" in block:  # метка кэша клиента должна дойти до провайдера
                    part["cache_control"] = block["cache_control"]
                pending.append(part)
            elif btype == "image":
                part = image_block_to_openai(block)
                if part:
                    pending.append(part)
            elif btype == "tool_use":
                tool_calls.append({
                    "id": block.get("id") or ("call_" + secrets.token_hex(8)),
                    "type": "function",
                    "function": {
                        "name": block.get("name") or "",
                        "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                    },
                })
            elif btype == "tool_result":
                if pending:
                    out.append({"role": role, "content": _finalize_parts(pending)})
                    del pending[:]
                out.append(tool_result_to_openai(block))
            elif btype in ("thinking", "redacted_thinking"):
                continue
            elif isinstance(block.get("text"), str):
                pending.append({"type": "text", "text": block["text"]})
        flush()
    return out


def anthropic_tools_to_openai(tools):
    out = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if not name:
            continue
        function = {"name": name}
        if isinstance(tool.get("description"), str):
            function["description"] = tool["description"]
        schema = tool.get("input_schema")
        function["parameters"] = schema if isinstance(schema, dict) else {"type": "object", "properties": {}}
        out.append({"type": "function", "function": function})
    return out


def tool_choice_to_openai(tool_choice):
    """auto -> auto, any -> required, tool -> {"type":"function",...}, none -> none."""
    if not isinstance(tool_choice, dict):
        return None
    ctype = tool_choice.get("type")
    if ctype == "auto":
        return "auto"
    if ctype == "any":
        return "required"
    if ctype == "none":
        return "none"
    if ctype == "tool" and tool_choice.get("name"):
        return {"type": "function", "function": {"name": tool_choice["name"]}}
    return None


def with_cache_control(content):
    """
    Новый content, у которого cache_control стоит на последнем непустом текстовом блоке.

    Возвращает:
      * строку content -> [{"type":"text","text":<строка>,"cache_control":{...}}];
      * список частей  -> копию списка с меткой на последней текстовой части;
      * None            -> текстового блока нет (метку ставить некуда).
    """
    if isinstance(content, str):
        if not content:
            return None
        return [{"type": "text", "text": content, "cache_control": dict(EPHEMERAL_CACHE_CONTROL)}]
    if isinstance(content, list):
        for index in range(len(content) - 1, -1, -1):
            part = content[index]
            if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                marked = dict(part)
                marked["cache_control"] = dict(EPHEMERAL_CACHE_CONTROL)
                result = list(content)
                result[index] = marked
                return result
    return None


def apply_auto_cache(messages, min_chars=DEFAULT_CACHE_MIN_CHARS):
    """
    Проставляет cache_control в OpenAI-сообщениях (те мутируют in place).
    Возвращает число поставленных брейкпоинтов.

    Правила:
      * system: если текст непустой и длиной >= min_chars — отдаём массивом
        с cache_control на текстовом блоке;
      * второй брейкпоинт: если сообщений >= 3 и последнее — assistant/tool,
        метка ставится на его последний текстовый блок (для user — не ставится);
      * где метка не нужна — форма сообщения не меняется (content остаётся строкой).
    """
    breakpoints = 0

    for message in messages:
        if isinstance(message, dict) and message.get("role") == "system":
            text = message.get("content")
            if isinstance(text, str) and text and len(text) >= min_chars:
                marked = with_cache_control(text)
                if marked is not None:
                    message["content"] = marked
                    breakpoints += 1
            break  # system-сообщение у нас максимум одно (первое)

    if len(messages) >= 3:
        last = messages[-1]
        if isinstance(last, dict) and last.get("role") in ("assistant", "tool"):
            marked = with_cache_control(last.get("content"))
            if marked is not None:
                last["content"] = marked
                breakpoints += 1

    return breakpoints


def count_cache_controls(payload):
    """
    Число клиентских cache_control в запросе (system/messages/tools).

    Нужно только для строки лога: сколько брейкпоинтов уже расставил клиент.
    Тела и тексты при этом не логируются.
    """
    count = 0
    system = payload.get("system")
    if isinstance(system, list):
        count += sum(1 for block in system if isinstance(block, dict) and "cache_control" in block)
    for message in payload.get("messages") or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            count += sum(1 for block in content if isinstance(block, dict) and "cache_control" in block)
    for tool in payload.get("tools") or []:
        if isinstance(tool, dict) and "cache_control" in tool:
            count += 1
    return count


def anthropic_cache_usage(usage):
    """
    Сводка кэша из usage Anthropic: создано / прочитано / вход.

    None — если провайдер поля кэша не прислал (тогда о кэше сказать нечего).
    """
    if not isinstance(usage, dict):
        return None
    created = usage.get("cache_creation_input_tokens")
    read = usage.get("cache_read_input_tokens")
    if created is None and read is None:
        return None

    def as_int(value):
        return value if isinstance(value, int) else 0

    return {
        "cache_creation": as_int(created),
        "cache_read": as_int(read),
        "input": as_int(usage.get("input_tokens")),
    }


def merge_anthropic_usage(acc, usage):
    """
    Дополняет накопленный usage новым куском (message_start -> message_delta).

    Поля кэша приходят один раз, в message_start; в message_delta обычно только
    output_tokens. Нули и отсутствующие поля уже собранное не затирают.
    """
    if not isinstance(usage, dict):
        return acc
    merged = dict(acc or {})
    for key, value in usage.items():
        if isinstance(value, int):
            if value or key not in merged:
                merged[key] = value
        elif key not in merged:
            merged[key] = value
    return merged


def cache_usage_from_sse_line(line):
    """
    usage из одной SSE-строки пасстхру Anthropic.

    Возвращает dict для message_start / message_delta, иначе None. Строку не
    пересобираем: клиенту она уже ушла как есть.
    """
    if isinstance(line, (bytes, bytearray)):
        text = bytes(line).decode("utf-8", "replace").strip()
    else:
        text = str(line).strip()
    if not text.startswith("data:"):
        return None
    data = text[len("data:"):].strip()
    if not data or data == "[DONE]":
        return None
    try:
        event = json.loads(data)
    except ValueError:
        return None
    if not isinstance(event, dict):
        return None
    if event.get("type") == "message_start":
        message = event.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        return usage if isinstance(usage, dict) else None
    if event.get("type") == "message_delta":
        usage = event.get("usage")
        return usage if isinstance(usage, dict) else None
    return None


def cache_usage_from_body(raw):
    """usage из нестримового тела ответа Anthropic. None, если разобрать не удалось."""
    try:
        parsed = json.loads(bytes(raw).decode("utf-8", "replace"))
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    usage = parsed.get("usage")
    return usage if isinstance(usage, dict) else None


def log_anthropic_cache_usage(usage):
    """
    Строка лога о кэше на маршруте Anthropic: сколько записано и прочитано.

    Нужна, чтобы работа кэша была видна по логу, а не только платным запросом.
    """
    summary = anthropic_cache_usage(usage)
    if summary is None:
        log.info("кэш: [anthropic] провайдер поля кэша не прислал")
        return
    log.info("кэш: [anthropic] создано=%d прочитано=%d вход=%d",
             summary["cache_creation"], summary["cache_read"], summary["input"])


def extract_effort(payload):
    """Достаёт уровень глубины из тела Anthropic. Пустая строка, если уровня нет."""
    if not isinstance(payload, dict):
        return ""
    config = payload.get("output_config")
    if isinstance(config, dict):
        value = config.get("effort")
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def anthropic_to_openai_request(payload, aliases, stream=None,
                                auto_cache=DEFAULT_AUTO_CACHE,
                                cache_min_chars=DEFAULT_CACHE_MIN_CHARS,
                                reasoning=DEFAULT_REASONING,
                                reasoning_off_prefixes=DEFAULT_REASONING_OFF_PREFIXES):
    """
    Тело запроса Anthropic -> тело запроса OpenAI.
    Возвращает dict: body / real_model / public_model / stream / cache_breakpoints.
    """
    if not isinstance(payload, dict):
        raise ValueError("тело запроса должно быть JSON-объектом")

    public_model = payload.get("model") or ""
    real_model = map_model(public_model, aliases)
    is_stream = bool(payload.get("stream")) if stream is None else bool(stream)

    messages = []
    system_text = system_to_text(payload.get("system"))
    if system_text:
        messages.append({"role": "system", "content": system_text})
    messages.extend(anthropic_messages_to_openai(payload.get("messages")))

    body = {"model": real_model, "messages": messages}

    cache_breakpoints = 0
    if auto_cache:
        try:
            cache_breakpoints = apply_auto_cache(messages, cache_min_chars)
        except Exception as exc:  # noqa: BLE001 - авто-кэш не должен ломать обычные запросы
            log.warning("авто-кэш: не удалось проставить метки: %s", exc)

    max_tokens = payload.get("max_tokens")
    if isinstance(max_tokens, int) and max_tokens > 0:
        body["max_tokens"] = max_tokens
    temperature = payload.get("temperature")
    if isinstance(temperature, (int, float)):
        body["temperature"] = temperature
    top_p = payload.get("top_p")
    if isinstance(top_p, (int, float)):
        body["top_p"] = top_p
    stop_sequences = payload.get("stop_sequences")
    if isinstance(stop_sequences, list) and stop_sequences:
        body["stop"] = [s for s in stop_sequences if isinstance(s, str)]

    tools = anthropic_tools_to_openai(payload.get("tools"))
    if tools:
        body["tools"] = tools
        choice = tool_choice_to_openai(payload.get("tool_choice"))
        if choice is not None:
            body["tool_choice"] = choice

    if is_stream:
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}

    # Глубина рассуждений из меню клиента. Anthropic присылает output_config.effort,
    # OpenAI-формат знает reasoning_effort. Без перевода выбор в меню терялся.
    effort = extract_effort(payload)
    if effort:
        body["reasoning_effort"] = EFFORT_TO_REASONING.get(effort, effort)

    # Отключение reasoning-канала. Дефект моделей DeepSeek у провайдера:
    # ответ иногда целиком уходит в reasoning, а content остаётся пустым;
    # клиент видит пустой ответ. {"enabled": false} гасит канал.
    if str(reasoning).strip().lower() == "off" and any(
        str(real_model).startswith(p) for p in (reasoning_off_prefixes or ())
    ):
        body["reasoning"] = {"enabled": False}

    return {
        "body": body,
        "real_model": real_model,
        "public_model": public_model,
        "stream": is_stream,
        "cache_breakpoints": cache_breakpoints,
    }


def anthropic_passthrough_request(payload, aliases, stream=None):
    """
    Тело запроса для нативного Anthropic-эндпоинта провайдера.

    Меняем только `model`; system, tools, tool_choice, thinking, cache_control и все
    прочие поля уходят как есть — ничего не пересобираем.
    """
    if not isinstance(payload, dict):
        raise ValueError("тело запроса должно быть JSON-объектом")

    public_model = payload.get("model") or ""
    real_model = map_model(public_model, aliases)
    body = dict(payload)
    body["model"] = real_model
    is_stream = bool(payload.get("stream")) if stream is None else bool(stream)
    if is_stream:
        body["stream"] = True
    return {"body": body, "real_model": real_model, "public_model": public_model, "stream": is_stream}


def estimate_input_tokens(payload):
    """Грубая оценка input_tokens: суммарные символы / 4 (спека это допускает)."""
    chars = len(system_to_text(payload.get("system")))
    for message in payload.get("messages") or []:
        if isinstance(message, dict):
            chars += len(content_to_text(message.get("content")))
    for tool in payload.get("tools") or []:
        if isinstance(tool, dict):
            chars += len(str(tool.get("name") or ""))
            chars += len(str(tool.get("description") or ""))
            try:
                chars += len(json.dumps(tool.get("input_schema") or {}, ensure_ascii=False))
            except (TypeError, ValueError):
                pass
    estimate = (chars + 3) // 4  # ceil(chars / 4)
    return estimate if estimate > 0 else 0


# ---------------------------------------------------------------------------
# Трансляция ответа: OpenAI -> Anthropic
# ---------------------------------------------------------------------------

FINISH_REASON_TO_STOP_REASON = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "end_turn",
    "null": "end_turn",
}

ANTHROPIC_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "invalid_request_error",
    422: "invalid_request_error",
    429: "rate_limit_error",
    500: "api_error",
    502: "api_error",
    503: "api_error",
    504: "api_error",
    529: "overloaded_error",
}


def map_finish_reason(finish_reason):
    if finish_reason is None:
        return "end_turn"
    return FINISH_REASON_TO_STOP_REASON.get(str(finish_reason), "end_turn")


def anthropic_error(status, message, error_type=None):
    """Тело ошибки в формате Anthropic."""
    try:
        status_int = int(status)
    except (TypeError, ValueError):
        status_int = 500
    if error_type is None:
        error_type = ANTHROPIC_ERROR_TYPES.get(
            status_int, "api_error" if status_int >= 500 else "invalid_request_error"
        )
    return {"type": "error", "error": {"type": error_type, "message": str(message)}}


def extract_reasoning(message):
    """
    Провайдер может вернуть "reasoning" (RouterAI) или "reasoning_content" (DeepSeek-стиль).
    Возвращает текст рассуждений, не теряя его при трансляции.
    """
    if not isinstance(message, dict):
        return ""
    for key in ("reasoning", "reasoning_content"):
        value = message.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            inner = value.get("content") or value.get("text")
            if isinstance(inner, str) and inner:
                return inner
        if isinstance(value, list):
            joined = "".join(
                str(item.get("text") or "") for item in value if isinstance(item, dict)
            )
            if joined:
                return joined
    return ""


def cached_tokens_from_usage(usage):
    """
    Прочитанные из кэша входные токены из OpenAI-совместимого usage
    (`prompt_tokens_details.cached_tokens`), либо None — провайдер их не сообщает.

    Формат `prompt_tokens_details` — стандартный для OpenAI-совместимых API;
    у Anthropic аналогичное поле называется `cache_read_input_tokens`.
    """
    if not isinstance(usage, dict):
        return None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and isinstance(details.get("cached_tokens"), int):
        return details["cached_tokens"]
    return None


def normalize_message_id(raw_id):
    """Anthropic ожидает id вида msg_*; id апстрима (chatcmpl-...) заменяем."""
    if isinstance(raw_id, str) and raw_id.startswith("msg_"):
        return raw_id
    return "msg_" + secrets.token_hex(12)


def message_content_from_openai(message):
    """message.content -> список блоков Anthropic (thinking + text + tool_use)."""
    content = []
    reasoning = extract_reasoning(message)
    if reasoning:
        content.append({"type": "thinking", "thinking": reasoning, "signature": ""})

    text = message.get("content")
    if isinstance(text, list):
        text = "".join(
            str(part.get("text") or "") for part in text if isinstance(part, dict)
        )
    if isinstance(text, str) and text:
        content.append({"type": "text", "text": text})

    # Спасение пустого ответа: модель иногда кладёт всё в reasoning, оставляя
    # content пустым — клиент показывает пустоту. Если текста нет, а рассуждение
    # есть, отдаём рассуждение как видимый текст (лучше это, чем пустой экран).
    has_tool_calls = bool(message.get("tool_calls"))
    if not (isinstance(text, str) and text) and not has_tool_calls and reasoning:
        content.append({"type": "text", "text": reasoning})

    for tool_call in message.get("tool_calls") or []:
        if not isinstance(tool_call, dict):
            continue
        function = tool_call.get("function") or {}
        raw_args = function.get("arguments")
        if isinstance(raw_args, str):
            stripped = raw_args.strip()
            if not stripped:
                args = {}
            else:
                try:
                    args = json.loads(stripped)
                except ValueError:
                    args = {"_raw_arguments": raw_args}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            args = {}
        content.append({
            "type": "tool_use",
            "id": tool_call.get("id") or ("toolu_" + secrets.token_hex(12)),
            "name": function.get("name") or "",
            "input": args,
        })

    if not content:
        content.append({"type": "text", "text": ""})
    return content


def openai_response_to_anthropic(response, public_model, input_tokens_estimate=0):
    """Полный (не стриминговый) ответ OpenAI -> объект message формата Anthropic."""
    if not isinstance(response, dict):
        raise ValueError("ответ апстрима не является JSON-объектом")
    choices = response.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") or {}

    content = message_content_from_openai(message)
    stop_reason = map_finish_reason(choice.get("finish_reason"))
    if any(block.get("type") == "tool_use" for block in content):
        stop_reason = "tool_use"

    usage = response.get("usage") or {}
    input_tokens = usage.get("prompt_tokens")
    from_provider = isinstance(input_tokens, int)
    if not from_provider:
        input_tokens = input_tokens_estimate
    output_tokens = usage.get("completion_tokens")
    if not isinstance(output_tokens, int):
        output_tokens = 0

    usage_out = {"input_tokens": int(input_tokens or 0), "output_tokens": int(output_tokens or 0)}
    # Anthropic считает кэш-чтение отдельно от input_tokens, а OpenAI включает его в prompt_tokens.
    cache_read = cached_tokens_from_usage(usage) if from_provider else None
    if cache_read is not None:
        usage_out["input_tokens"] = max(0, usage_out["input_tokens"] - cache_read)
        usage_out["cache_read_input_tokens"] = cache_read

    return {
        "id": normalize_message_id(response.get("id")),
        "type": "message",
        "role": "assistant",
        "model": public_model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage_out,
    }


# ---------------------------------------------------------------------------
# SSE: генерация и стриминговый транслятор
# ---------------------------------------------------------------------------


def sse_event(event, data):
    """Одно SSE-событие. json.dumps не оставляет сырых переводов строк — формат валиден."""
    return "event: %s\ndata: %s\n\n" % (event, json.dumps(data, ensure_ascii=False))


class StreamTranslator:
    """
    Преобразует поток OpenAI-чанков в валидную последовательность SSE-событий Anthropic:

        message_start
        content_block_start / content_block_delta* / content_block_stop  (thinking|text|tool_use)
        message_delta (stop_reason + usage)
        message_stop

    Блоки открываются строго последовательно (Anthropic не допускает вложенность).
    """

    def __init__(self, public_model, msg_id=None, input_tokens_estimate=0):
        self.public_model = public_model
        self.msg_id = normalize_message_id(msg_id)
        self.input_tokens_estimate = int(input_tokens_estimate or 0)

        self.index = -1            # индекс текущего content-блока
        self.block_index = None
        self.block_kind = None     # None | "thinking" | "text" | "tool_use"
        self.tool_block_by_oai_index = {}
        self.has_tool_use = False

        self.started = False
        self.finished = False
        self.finish_reason = None
        self.prompt_tokens = None
        self.completion_tokens = None
        self.cached_tokens = None
        self.out_chars = 0
        self.message_delta_sent = False

    # -- вспомогательное -----------------------------------------------------

    def _start_message(self):
        self.started = True
        return sse_event("message_start", {
            "type": "message_start",
            "message": {
                "id": self.msg_id,
                "type": "message",
                "role": "assistant",
                "model": self.public_model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": self.input_tokens_estimate,
                    "output_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            },
        })

    def _close_block(self):
        if self.block_kind is None:
            return None
        event = sse_event("content_block_stop", {"type": "content_block_stop", "index": self.block_index})
        self.block_kind = None
        self.block_index = None
        return event

    def _open_block(self, kind):
        """Закрывает предыдущий блок и открывает новый. Для tool_use start пишет вызывающий."""
        events = []
        previous = self._close_block()
        if previous:
            events.append(previous)
        self.index += 1
        self.block_index = self.index
        self.block_kind = kind
        if kind == "thinking":
            events.append(sse_event("content_block_start", {
                "type": "content_block_start",
                "index": self.block_index,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            }))
        elif kind == "text":
            events.append(sse_event("content_block_start", {
                "type": "content_block_start",
                "index": self.block_index,
                "content_block": {"type": "text", "text": ""},
            }))
        return events

    def _json_delta(self, index, partial_json):
        return sse_event("content_block_delta", {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "input_json_delta", "partial_json": partial_json},
        })

    # -- обработка чанков ----------------------------------------------------

    def _tool_call_delta(self, tool_call):
        events = []
        try:
            oai_index = int(tool_call.get("index") or 0)
        except (TypeError, ValueError):
            oai_index = 0
        function = tool_call.get("function") or {}
        arguments = function.get("arguments")

        if oai_index in self.tool_block_by_oai_index:
            block_index = self.tool_block_by_oai_index[oai_index]
            if self.block_kind == "tool_use" and self.block_index == block_index:
                if isinstance(arguments, str) and arguments:
                    events.append(self._json_delta(block_index, arguments))
            else:
                log.warning("stream: аргументы tool_calls[%s] пришли после закрытия блока — пропущены", oai_index)
            return events

        events.extend(self._open_block("tool_use"))
        self.tool_block_by_oai_index[oai_index] = self.block_index
        self.has_tool_use = True
        events.append(sse_event("content_block_start", {
            "type": "content_block_start",
            "index": self.block_index,
            "content_block": {
                "type": "tool_use",
                "id": tool_call.get("id") or ("toolu_" + secrets.token_hex(12)),
                "name": function.get("name") or "",
                "input": {},
            },
        }))
        if isinstance(arguments, str) and arguments:
            events.append(self._json_delta(self.block_index, arguments))
        return events

    def feed(self, chunk):
        """Один распарсенный чанк OpenAI -> список SSE-строк для отправки клиенту."""
        events = []
        if not isinstance(chunk, dict):
            return events
        if not self.started:
            events.append(self._start_message())

        usage = chunk.get("usage")
        if isinstance(usage, dict):
            if isinstance(usage.get("prompt_tokens"), int):
                self.prompt_tokens = usage["prompt_tokens"]
            if isinstance(usage.get("completion_tokens"), int):
                self.completion_tokens = usage["completion_tokens"]
            cached = cached_tokens_from_usage(usage)
            if cached is not None:
                self.cached_tokens = cached

        choices = chunk.get("choices") or []
        choice = choices[0] if choices and isinstance(choices[0], dict) else None
        if choice is None:
            return events

        delta = choice.get("delta") or {}

        reasoning = extract_reasoning(delta)
        if reasoning:
            if self.block_kind != "thinking":
                events.extend(self._open_block("thinking"))
            self.out_chars += len(reasoning)
            events.append(sse_event("content_block_delta", {
                "type": "content_block_delta",
                "index": self.block_index,
                "delta": {"type": "thinking_delta", "thinking": reasoning},
            }))

        text = delta.get("content")
        if isinstance(text, list):
            text = "".join(str(part.get("text") or "") for part in text if isinstance(part, dict))
        if isinstance(text, str) and text:
            if self.block_kind != "text":
                events.extend(self._open_block("text"))
            self.out_chars += len(text)
            events.append(sse_event("content_block_delta", {
                "type": "content_block_delta",
                "index": self.block_index,
                "delta": {"type": "text_delta", "text": text},
            }))

        for tool_call in delta.get("tool_calls") or []:
            if isinstance(tool_call, dict):
                events.extend(self._tool_call_delta(tool_call))

        finish_reason = choice.get("finish_reason")
        if finish_reason:
            self.finish_reason = finish_reason
        return events

    def finalize(self):
        """Закрывает блоки, шлёт message_delta + message_stop. Идемпотентно."""
        if self.finished:
            return []
        events = []
        if not self.started:
            events.append(self._start_message())
        closing = self._close_block()
        if closing:
            events.append(closing)

        if not self.message_delta_sent:
            stop_reason = map_finish_reason(self.finish_reason)
            if self.has_tool_use or stop_reason == "tool_use":
                stop_reason = "tool_use"
            if isinstance(self.completion_tokens, int):
                output_tokens = self.completion_tokens
            else:
                output_tokens = (self.out_chars + 3) // 4
            usage = {"output_tokens": int(output_tokens)}
            input_tokens = self.prompt_tokens
            from_provider = isinstance(input_tokens, int)
            if not from_provider:
                input_tokens = self.input_tokens_estimate
            if input_tokens:
                usage["input_tokens"] = int(input_tokens)
            if self.cached_tokens is not None and from_provider:
                usage["input_tokens"] = max(0, usage.get("input_tokens", 0) - self.cached_tokens)
                usage["cache_read_input_tokens"] = self.cached_tokens
            events.append(sse_event("message_delta", {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": usage,
            }))
            self.message_delta_sent = True

        events.append(sse_event("message_stop", {"type": "message_stop"}))
        self.finished = True
        return events


# ---------------------------------------------------------------------------
# Аутентификация клиента
# ---------------------------------------------------------------------------


def extract_client_token(headers):
    """
    Токен из заголовков клиента: x-api-key либо Authorization: Bearer.
    Значения не логируются нигде.
    """
    api_key = headers.get("x-api-key")
    if api_key:
        return api_key.strip()
    authorization = headers.get("Authorization") or ""
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


# ---------------------------------------------------------------------------
# Работа с апстримом
# ---------------------------------------------------------------------------


def upstream_error_message(raw_body):
    """Достаёт человекочитаемое сообщение из ошибки OpenAI-провайдера."""
    try:
        parsed = json.loads(raw_body.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        text = raw_body.decode("utf-8", "replace").strip()
        return text[:500] if text else "upstream returned an error"
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("type")
            if message:
                return str(message)
        if isinstance(error, str):
            return error
        if isinstance(parsed.get("message"), str):
            return parsed["message"]
    return json.dumps(parsed, ensure_ascii=False)[:500]


def upstream_headers(cfg, stream):
    return {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "Authorization": "Bearer " + cfg["upstream_api_key"],
        "User-Agent": "claude-desktop-gateway/1.0",
    }


def anthropic_upstream_headers(cfg, stream, client_headers=None):
    """
    Заголовки для нативного Anthropic-эндпоинта провайдера:
    x-api-key + anthropic-version + anthropic-beta.

    anthropic-version и anthropic-beta пробрасываем от клиента: в beta-заголовке
    клиент передаёт команды кэша (продлённый TTL) и прочие бетá-возможности.
    Без проброса такие команды до провайдера не доходили.
    """
    version = ""
    beta = ""
    if client_headers is not None:
        try:
            version = (client_headers.get("anthropic-version") or "").strip()
            beta = (client_headers.get("anthropic-beta") or "").strip()
        except Exception:  # noqa: BLE001 - заголовки не должны валить запрос
            version = ""
            beta = ""
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "x-api-key": cfg["upstream_api_key"],
        "anthropic-version": version or ANTHROPIC_VERSION_DEFAULT,
        "User-Agent": "claude-desktop-gateway/1.0",
    }
    if beta:
        headers["anthropic-beta"] = beta
    return headers


# ---------------------------------------------------------------------------
# HTTP-сервер
# ---------------------------------------------------------------------------


class GatewayServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, cfg):
        self.cfg = cfg
        super().__init__(address, handler)


class GatewayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "claude-desktop-gateway/1.0"
    sys_version = ""

    # -- инфраструктура ------------------------------------------------------

    def log_message(self, fmt, *args):  # глушим стандартный лог BaseHTTPRequestHandler
        log.debug("http: " + fmt, *args)

    @property
    def cfg(self):
        return self.server.cfg

    def _write_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _write_raw(self, status, body, content_type="application/json"):
        """Ответ апстрима как есть: тот же статус, то же тело, без пересборки."""
        self.send_response(status)
        self.send_header("Content-Type", content_type or "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _write_error(self, status, message, error_type=None):
        self._write_json(status, anthropic_error(status, message, error_type))

    def _write_chunk(self, data):
        self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
        self.wfile.flush()

    def _finish_chunked(self):
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return b""
        if length > MAX_BODY_BYTES:
            raise ValueError("тело запроса слишком большое (%d байт)" % length)
        return self.rfile.read(length)

    def _authorized(self):
        token = self.cfg.get("local_token") or ""
        if not token:
            return True
        provided = extract_client_token(self.headers)
        return bool(provided) and secrets.compare_digest(provided, token)

    def _log_line(self, method, path, model_mapping, status, started, route=None):
        elapsed_ms = (time.time() - started) * 1000.0
        route_suffix = " [%s]" % route if route else ""
        log.info(
            "%s %s model=%s%s status=%s %.0fms",
            method, path, model_mapping or "-", route_suffix, status, elapsed_ms,
        )

    # -- маршруты ------------------------------------------------------------

    def do_GET(self):  # noqa: N802 (имя задано базовым классом)
        started = time.time()
        url = urllib.parse.urlsplit(self.path)
        path = url.path.rstrip("/") or "/"
        if path == "/health":
            self._write_json(200, {"ok": True, "upstream": self.cfg["upstream_base_url"]})
            self._log_line("GET", path, None, 200, started)
            return
        if path == "/v1/models":
            self._handle_models(url.query, started)
            return
        self._write_error(404, "Not found: %s" % path, "not_found_error")
        self._log_line("GET", path, None, 404, started)

    def _handle_models(self, query, started):
        """
        GET /v1/models — список публичных имён из models.json (одна страница).

        nextCursor не отдаём: приложение считает ответ полным и не дозапрашивает.
        """
        if not self._authorized():
            self._write_error(401, "Invalid or missing gateway token", "authentication_error")
            self._log_line("GET", "/v1/models", None, 401, started)
            return
        params = urllib.parse.parse_qs(query or "")
        limit = (params.get("limit") or [None])[0]
        names = apply_models_limit(
            load_public_models(self.cfg.get("models_path", MODELS_PATH)), limit)
        self._write_json(200, build_models_payload(names))
        self._log_line("GET", "/v1/models", None, 200, started)

    def do_POST(self):  # noqa: N802
        started = time.time()
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        if path == "/v1/messages":
            try:
                self._handle_messages(started)
            except (BrokenPipeError, ConnectionResetError) as exc:
                log.info("клиент разорвал соединение (/v1/messages): %s", exc)
            except Exception as exc:  # noqa: BLE001
                log.exception("необработанная ошибка /v1/messages: %s", exc)
                try:
                    self._write_error(500, "internal gateway error: %s" % exc, "api_error")
                except Exception:  # noqa: BLE001
                    pass
            return
        if path == "/v1/messages/count_tokens":
            self._handle_count_tokens(started)
            return
        self._write_error(404, "Not found: %s" % path, "not_found_error")
        self._log_line("POST", path, None, 404, started)

    # -- /v1/messages --------------------------------------------------------

    def _handle_messages(self, started):
        if not self._authorized():
            self._write_error(401, "Invalid or missing gateway token", "authentication_error")
            self._log_line("POST", "/v1/messages", None, 401, started)
            return

        try:
            raw = self._read_body()
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(payload, dict):
                raise ValueError("тело запроса должно быть JSON-объектом")
        except Exception as exc:  # noqa: BLE001
            self._write_error(400, "Invalid request body: %s" % exc, "invalid_request_error")
            self._log_line("POST", "/v1/messages", None, 400, started)
            return

        # Гибридный роутинг: путь выбирается по реальному id провайдера.
        real_model = map_model(payload.get("model") or "", self.cfg["aliases"])

        route = route_for_model(real_model, self.cfg["anthropic_prefixes"])
        try:
            if route == ROUTE_ANTHROPIC:
                plan = anthropic_passthrough_request(payload, self.cfg["aliases"])
            else:
                plan = anthropic_to_openai_request(
                    payload, self.cfg["aliases"],
                    auto_cache=self.cfg["auto_cache"],
                    cache_min_chars=self.cfg["cache_min_chars"],
                    reasoning=self.cfg["reasoning"],
                )
        except Exception as exc:  # noqa: BLE001
            self._write_error(400, "Cannot translate request: %s" % exc, "invalid_request_error")
            self._log_line("POST", "/v1/messages", None, 400, started)
            return
        plan["route"] = route

        model_mapping = "%s -> %s" % (plan["public_model"], plan["real_model"])
        # Поля и размер — можно, тела пользовательских сообщений — нельзя.
        log.info(
            "запрос: fields=%s bytes=%d stream=%s route=%s",
            ",".join(sorted(payload.keys())), len(raw), plan["stream"], route,
        )
        if route == ROUTE_ANTHROPIC:
            # Метки кэша клиента уходят провайдеру как есть; шлюз их не считает своими.
            log.info("кэш: [anthropic] клиентских брейкпоинтов=%d (pass-through)",
                     count_cache_controls(payload))
        else:
            log.info("кэш: [openai] авто-брейкпоинтов=%d min_chars=%d",
                     plan.get("cache_breakpoints", 0), self.cfg["cache_min_chars"])
        input_estimate = estimate_input_tokens(payload)

        if plan["stream"]:
            if route == ROUTE_ANTHROPIC:
                self._passthrough_stream(plan, model_mapping, started)
            else:
                self._stream_messages(plan, model_mapping, input_estimate, started)
        else:
            if route == ROUTE_ANTHROPIC:
                self._passthrough_nonstream(plan, model_mapping, started)
            else:
                self._nonstream_messages(plan, model_mapping, input_estimate, started)

    def _nonstream_messages(self, plan, model_mapping, input_estimate, started):
        body_bytes = json.dumps(plan["body"], ensure_ascii=False).encode("utf-8")
        conn = None
        try:
            conn = open_upstream_connection(self.cfg["upstream_base_url"])
            conn.request("POST", self.cfg["upstream_path"], body=body_bytes,
                         headers=upstream_headers(self.cfg, stream=False))
            if conn.sock is not None:
                conn.sock.settimeout(READ_TIMEOUT_SECONDS)
            response = conn.getresponse()
            status = response.status
            raw = response.read()
        except Exception as exc:  # noqa: BLE001
            log.warning("апстрим недоступен: %s", exc)
            self._write_error(502, "Upstream request failed: %s" % exc, "api_error")
            self._log_line("POST", "/v1/messages", model_mapping, 502, started, route=plan.get("route"))
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

        if status != 200:
            message = upstream_error_message(raw)
            self._write_error(status, message)
            self._log_line("POST", "/v1/messages", model_mapping, status, started, route=plan.get("route"))
            return

        try:
            parsed = json.loads(raw.decode("utf-8"))
            result = openai_response_to_anthropic(parsed, plan["public_model"], input_estimate)
        except Exception as exc:  # noqa: BLE001
            self._write_error(502, "Bad upstream response: %s" % exc, "api_error")
            self._log_line("POST", "/v1/messages", model_mapping, 502, started, route=plan.get("route"))
            return

        self._write_json(200, result)
        self._log_line("POST", "/v1/messages", model_mapping, 200, started, route=plan.get("route"))

    def _stream_messages(self, plan, model_mapping, input_estimate, started):
        body_bytes = json.dumps(plan["body"], ensure_ascii=False).encode("utf-8")
        conn = None
        try:
            conn = open_upstream_connection(self.cfg["upstream_base_url"])
            conn.request("POST", self.cfg["upstream_path"], body=body_bytes,
                         headers=upstream_headers(self.cfg, stream=True))
            response = conn.getresponse()
            status = response.status

            if status != 200:
                raw = response.read()
                message = upstream_error_message(raw)
                self._write_error(status, message)
                self._log_line("POST", "/v1/messages", model_mapping, status, started, route=plan.get("route"))
                return

            # Чтение апстрима уходит в отдельный поток с блокирующим сокетом:
            # главный поток шлёт SSE-ping при простое (модель "думает" >15 c), и
            # никакие таймауты не рвут стрим.
            try:
                if conn.sock is not None:
                    conn.sock.settimeout(None)
            except Exception:  # noqa: BLE001
                pass

            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            translator = StreamTranslator(plan["public_model"], input_tokens_estimate=input_estimate)
            line_queue = queue.Queue()

            def reader():
                try:
                    while True:
                        line = response.readline()
                        if not line:
                            break
                        line_queue.put(("line", line))
                    line_queue.put(("eof", None))
                except Exception as exc:  # noqa: BLE001
                    line_queue.put(("error", exc))

            threading.Thread(target=reader, name="upstream-reader", daemon=True).start()

            finalized = False
            while True:
                try:
                    kind, value = line_queue.get(timeout=PING_INTERVAL_SECONDS)
                except queue.Empty:
                    self._write_chunk(sse_event("ping", {"type": "ping"}).encode("utf-8"))
                    continue

                if kind == "line":
                    line = value.decode("utf-8", "replace").strip()
                    if not line or line.startswith(":") or line.startswith("event:"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        log.warning("stream: не удалось распарсить чанк апстрима (%d байт)", len(data))
                        continue
                    for event in translator.feed(chunk):
                        self._write_chunk(event.encode("utf-8"))
                elif kind == "error":
                    log.warning("stream: ошибка чтения апстрима: %s", value)
                    for event in translator.finalize():
                        self._write_chunk(event.encode("utf-8"))
                    finalized = True
                    self._write_chunk(sse_event("error", anthropic_error(
                        502, "Upstream stream error: %s" % value, "api_error")).encode("utf-8"))
                    break
                else:  # eof
                    break

            if not finalized:
                for event in translator.finalize():
                    self._write_chunk(event.encode("utf-8"))
            self._finish_chunked()
            self._log_line("POST", "/v1/messages", model_mapping, 200, started, route=plan.get("route"))
        except (BrokenPipeError, ConnectionResetError) as exc:
            log.info("клиент прервал стрим: %s", exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    # -- пасс-тру на нативный Anthropic-эндпоинт провайдера ------------------

    def _passthrough_nonstream(self, plan, model_mapping, started):
        """Ответ нативного эндпоинта (статус + тело) отдаётся клиенту как есть."""
        body_bytes = json.dumps(plan["body"], ensure_ascii=False).encode("utf-8")
        conn = None
        try:
            conn = open_upstream_connection(self.cfg["upstream_base_url"])
            conn.request("POST", self.cfg["upstream_messages_path"], body=body_bytes,
                         headers=anthropic_upstream_headers(
                             self.cfg, stream=False, client_headers=self.headers))
            if conn.sock is not None:
                conn.sock.settimeout(READ_TIMEOUT_SECONDS)
            response = conn.getresponse()
            status = response.status
            content_type = response.getheader("Content-Type") or "application/json"
            raw = response.read()
        except Exception as exc:  # noqa: BLE001
            log.warning("пасс-тру: апстрим недоступен: %s", exc)
            self._write_error(502, "Upstream request failed: %s" % exc, "api_error")
            self._log_line("POST", "/v1/messages", model_mapping, 502, started, route=plan.get("route"))
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

        # Тело и статус не пересобираем; разбираем только usage — чтобы в логе
        # было видно, пишется ли кэш и читается ли он.
        log_anthropic_cache_usage(cache_usage_from_body(raw))
        self._write_raw(status, raw, content_type)
        self._log_line("POST", "/v1/messages", model_mapping, status, started, route=plan.get("route"))

    def _passthrough_stream(self, plan, model_mapping, started):
        """
        SSE-поток провайдера клиенту — байт-в-байт: пробрасываются и строки-комментарии
        (": PROCESSING"), и строки event:/data:. Ничего не парсим и не пересобираем.

        При простое апстрима > PING_INTERVAL_SECONDS клиенту уходит SSE-ping — тот же
        приём, что в _stream_messages: чтение апстрима живёт в отдельном потоке, а
        главный поток будится по таймауту очереди, так что «думающая» модель не рвёт стрим.
        """
        body_bytes = json.dumps(plan["body"], ensure_ascii=False).encode("utf-8")
        conn = None
        try:
            conn = open_upstream_connection(self.cfg["upstream_base_url"])
            conn.request("POST", self.cfg["upstream_messages_path"], body=body_bytes,
                         headers=anthropic_upstream_headers(
                             self.cfg, stream=True, client_headers=self.headers))
            response = conn.getresponse()
            status = response.status

            if status != 200:
                # Ошибку провайдера тоже отдаём как есть (статус + тело).
                content_type = response.getheader("Content-Type") or "application/json"
                raw = response.read()
                self._write_raw(status, raw, content_type)
                self._log_line("POST", "/v1/messages", model_mapping, status, started, route=plan.get("route"))
                return

            # Блокирующий сокет: о таймаутах заботится главный поток (ping по простою).
            try:
                if conn.sock is not None:
                    conn.sock.settimeout(None)
            except Exception:  # noqa: BLE001
                pass

            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            usage_acc = None
            line_queue = queue.Queue()

            def reader():
                try:
                    while True:
                        line = response.readline()
                        if not line:
                            break
                        line_queue.put(("line", line))
                    line_queue.put(("eof", None))
                except Exception as exc:  # noqa: BLE001
                    line_queue.put(("error", exc))

            threading.Thread(target=reader, name="upstream-reader", daemon=True).start()

            while True:
                try:
                    kind, value = line_queue.get(timeout=PING_INTERVAL_SECONDS)
                except queue.Empty:
                    self._write_chunk(sse_event("ping", {"type": "ping"}).encode("utf-8"))
                    continue

                if kind == "line":
                    self._write_chunk(value)  # байт-в-байт, строки не декодируем
                    if b"message_start" in value or b"message_delta" in value:
                        usage_acc = merge_anthropic_usage(
                            usage_acc, cache_usage_from_sse_line(value))
                elif kind == "error":
                    log.warning("пасс-тру: ошибка чтения апстрима: %s", value)
                    self._write_chunk(sse_event("error", anthropic_error(
                        502, "Upstream stream error: %s" % value, "api_error")).encode("utf-8"))
                    break
                else:  # eof
                    break

            self._finish_chunked()
            log_anthropic_cache_usage(usage_acc)
            self._log_line("POST", "/v1/messages", model_mapping, 200, started, route=plan.get("route"))
        except (BrokenPipeError, ConnectionResetError) as exc:
            log.info("клиент прервал стрим: %s", exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    # -- /v1/messages/count_tokens ------------------------------------------

    def _handle_count_tokens(self, started):
        if not self._authorized():
            self._write_error(401, "Invalid or missing gateway token", "authentication_error")
            self._log_line("POST", "/v1/messages/count_tokens", None, 401, started)
            return
        try:
            raw = self._read_body()
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(payload, dict):
                raise ValueError("тело запроса должно быть JSON-объектом")
        except Exception as exc:  # noqa: BLE001
            self._write_error(400, "Invalid request body: %s" % exc, "invalid_request_error")
            self._log_line("POST", "/v1/messages/count_tokens", None, 400, started)
            return

        tokens = estimate_input_tokens(payload)
        mapping = map_model(payload.get("model") or "", self.cfg["aliases"])
        model_mapping = "%s -> %s" % (payload.get("model") or "", mapping)
        self._write_json(200, {"input_tokens": tokens})
        self._log_line("POST", "/v1/messages/count_tokens", model_mapping, 200, started)


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description="Локальный HTTPS-шлюз Anthropic Messages -> OpenAI (для Claude Desktop 3p)"
    )
    parser.add_argument("--host", default=os.environ.get("GATEWAY_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GATEWAY_PORT", str(DEFAULT_PORT))))
    parser.add_argument("--cert", default=os.path.join(CERTS_DIR, "server.crt"))
    parser.add_argument("--key", default=os.path.join(CERTS_DIR, "server.key"))
    parser.add_argument("--aliases", default=ALIASES_PATH)
    parser.add_argument("--log-file", default=LOG_PATH)
    parser.add_argument("--token", default=None,
                        help="локальный токен; по умолчанию env GATEWAY_LOCAL_TOKEN (пусто = без проверки)")
    parser.add_argument("--upstream-base-url", default=None)
    parser.add_argument("--upstream-api-key", default=None)
    parser.add_argument("--auto-cache", default=None, metavar="on|off",
                        help="авто-cache_control на OpenAI-пути; по умолчанию env GATEWAY_AUTO_CACHE или on")
    parser.add_argument("--cache-min-chars", type=int, default=None, metavar="N",
                        help="мин. длина system-текста для кэш-метки; по умолчанию env GATEWAY_CACHE_MIN_CHARS или %d"
                             % DEFAULT_CACHE_MIN_CHARS)
    parser.add_argument("--reasoning", default=os.environ.get("GATEWAY_REASONING"), metavar="on|off",
                        help="off = отключать канал reasoning у моделей из DEFAULT_REASONING_OFF_PREFIXES"
                             " (по умолчанию off)")
    return parser


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    setup_logging(args.log_file)

    aliases = load_aliases(args.aliases)
    base_url = (args.upstream_base_url or "").strip()
    api_key = (args.upstream_api_key or "").strip()
    source = "cli" if (base_url and api_key) else ""
    if not (base_url and api_key):
        try:
            cfg_base, cfg_key, cfg_source = read_upstream_config()
        except RuntimeError as exc:
            log.error("не найден ключ провайдера: %s", exc)
            return 2
        base_url = base_url or cfg_base
        api_key = api_key or cfg_key
        source = source or cfg_source

    if not api_key:
        log.error("не найден ключ провайдера: задайте UPSTREAM_API_KEY или проверьте тег %s в Связке", KEYCHAIN_TAG)
        return 2

    local_token = (resolve_local_token(args.token) or "").strip()

    auto_cache_raw = args.auto_cache
    if auto_cache_raw is None:
        auto_cache_raw = os.environ.get("GATEWAY_AUTO_CACHE")
    auto_cache = normalize_on_off(auto_cache_raw, "on" if DEFAULT_AUTO_CACHE else "off") == "on"

    reasoning_mode = normalize_on_off(args.reasoning, DEFAULT_REASONING)

    if args.cache_min_chars is not None:
        cache_min_chars = max(0, args.cache_min_chars)
    else:
        cache_min_chars = max(0, env_int("GATEWAY_CACHE_MIN_CHARS", DEFAULT_CACHE_MIN_CHARS))

    cfg = {
        "aliases": aliases,
        "models_path": MODELS_PATH,
        "local_token": local_token,
        "upstream_base_url": base_url,
        "upstream_path": upstream_path_for(base_url),
        "upstream_messages_path": upstream_messages_path_for(base_url),
        "upstream_api_key": api_key,
        "anthropic_prefixes": load_anthropic_prefixes(args.aliases),
        "auto_cache": auto_cache,
        "cache_min_chars": cache_min_chars,
        "reasoning": reasoning_mode,
    }

    if not os.path.exists(args.cert) or not os.path.exists(args.key):
        log.error("не найдены сертификаты (%s / %s). Сначала выполните ./gen_cert.sh", args.cert, args.key)
        return 3

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(args.cert, args.key)
    try:
        context.minimum_version = ssl.TLSVersion.TLSv1_2
    except (ValueError, AttributeError):
        pass

    server = GatewayServer((args.host, args.port), GatewayHandler, cfg)
    server.socket = context.wrap_socket(server.socket, server_side=True)

    log.info("шлюз слушает https://%s:%d", args.host, args.port)
    parsed_upstream = urllib.parse.urlsplit(base_url)
    log.info(
        "апстрим: %s://%s%s (ключ: %s)",
        parsed_upstream.scheme, parsed_upstream.netloc, cfg["upstream_path"], source,
    )
    log.info("локальная проверка токена: %s", "включена" if local_token else "выключена (GATEWAY_LOCAL_TOKEN пуст)")
    log.info("алиасы моделей: %s", json.dumps(aliases, ensure_ascii=False, sort_keys=True))
    public_rows = load_public_models(MODELS_PATH)
    log.info("публичные модели (/v1/models): %s",
             ", ".join(r.get("id", "?") for r in public_rows) or "(пусто — проверьте models.json)")
    log.info(
        "гибридный роутинг: [anthropic] префиксы %s -> %s, остальное [openai] -> %s",
        ", ".join(cfg["anthropic_prefixes"]), cfg["upstream_messages_path"], cfg["upstream_path"],
    )
    log.info("авто-кэш: %s (min_chars=%d, только OpenAI-путь)",
             "вкл" if cfg["auto_cache"] else "выкл", cfg["cache_min_chars"])

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("остановка по Ctrl+C")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
