#!/usr/bin/env python3
"""Пробный запрос к API Thermos Proxy 1.1.0 (задача 2 плана).

Скрипт только для локального запуска владельцем. Использует только стандартную
библиотеку Python 3.11+, сторонних пакетов не нужно.

Что делает:
1. POST /api/v1/gifts с телом {"ordering": "PRICE_ASC", "page": 1, "per_page": 10}
   без заголовка X-Auth-Key (по спецификации ключ необязателен).
2. Печатает таблицу до 10 лотов.
3. Ждёт не менее 1.5 с и перепроверяет первый лот через
   GET /api/v1/gifts/{marketplace}/{external_id}, сравнивает цену и печатает
   ключи metadata.
4. Печатает до 3 лотов для ручной сверки владельцем на маркете.

Ошибки сети/TLS, HTTP-статусы и неожиданный формат ответа обрабатываются без
traceback: печатается понятный текст, код выхода ненулевой.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

BASE_URL = "https://proxy.thermos.gifts"
SEARCH_PATH = "/api/v1/gifts"
TON_NANOTONS = 1_000_000_000
TIMEOUT_SECONDS = 20.0
PAUSE_SECONDS = 1.5
SEARCH_BODY: dict[str, Any] = {
    "ordering": "PRICE_ASC",
    "page": 1,
    "per_page": 10,
}
MAX_ROWS = 10
MAX_MANUAL_ROWS = 3


class ProbeError(Exception):
    """Ошибка пробного запроса с понятным текстом для человека."""


def _reason_text(reason: Any) -> str:
    """Понятный текст причины ошибки соединения."""
    if isinstance(reason, str):
        return reason
    return f"{type(reason).__name__}: {reason}"


def http_request(
    method: str, url: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, str], bytes]:
    """Один HTTP-запрос. Возвращает (статус, заголовки, тело) или бросает ProbeError.

    HTTP-статусы не считаются исключением: их разбирает вызывающий код, чтобы
    напечатать аккуратное сообщение с началом тела ответа.
    """
    headers = {
        "Accept": "application/json",
        "User-Agent": "pai-gifts-probe/1.0",
    }
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        # HTTPError — это тоже ответ сервера, просто с неуспешным статусом.
        return exc.code, dict(exc.headers), exc.read()
    except urllib.error.URLError as exc:
        raise ProbeError(
            f"не удалось соединиться: {method} {url} — {_reason_text(exc.reason)}"
        ) from exc
    except ssl.SSLError as exc:
        raise ProbeError(f"ошибка TLS: {method} {url} — {exc}") from exc
    except (TimeoutError, socket.timeout) as exc:
        raise ProbeError(f"таймаут {TIMEOUT_SECONDS:g} с: {method} {url}") from exc
    except http.client.HTTPException as exc:
        raise ProbeError(f"некорректный HTTP-ответ: {method} {url} — {exc}") from exc
    except OSError as exc:
        raise ProbeError(f"ошибка соединения/TLS: {method} {url} — {exc}") from exc


def parse_json_response(raw: bytes, url: str) -> Any:
    """Разобрать тело ответа как JSON или бросить ProbeError с понятным текстом."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProbeError(f"ответ не в UTF-8: {url} — {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        snippet = text.strip()[:200]
        raise ProbeError(
            f"ответ не является JSON: {url} — {exc}. Начало ответа: {snippet!r}"
        ) from exc


def field_text(item: Any, key: str) -> str | None:
    """Достать текстовое поле лота. Возвращает None, если поля нет.

    Поле может прийти строкой, числом или объектом вида {"name": ...} — все эти
    случаи не должны ронять скрипт.
    """
    if not isinstance(item, dict):
        return None
    value = item.get(key)
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("name")
        if value is None:
            return None
    if isinstance(value, (list, dict)):
        return None
    text = str(value).strip()
    return text or None


def parse_nanotons(value: Any) -> int | None:
    """Цена из ответа (число или строка нанотонов) в целые нанотоны.

    Возвращает None, если значение не число.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    if isinstance(value, str):
        text = value.strip().replace("_", "")
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            pass
        try:
            return int(round(float(text)))
        except ValueError:
            return None
    return None


def format_ton(nanotons: int) -> str:
    """Нанотоны в строку вида 7.650000000 целочисленным делением, без float."""
    sign = "-" if nanotons < 0 else ""
    whole, fraction = divmod(abs(nanotons), TON_NANOTONS)
    return f"{sign}{whole}.{fraction:09d}"


def price_ton_text(item: Any) -> str:
    """Цена лота в TON строкой; честно сообщает, если поля нет или это не число."""
    if not isinstance(item, dict) or item.get("price") is None:
        return "(нет)"
    nanotons = parse_nanotons(item.get("price"))
    if nanotons is None:
        return f"(не число: {item.get('price')!r})"
    return format_ton(nanotons)


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    """Простая таблица с выравниванием по ширине колонок."""
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    print("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)))


def print_limit_headers(headers: dict[str, str], label: str) -> None:
    """Показать заголовки лимитов, если они есть; иначе честно сказать, что их нет."""
    interesting = {
        key: value
        for key, value in headers.items()
        if "rate" in key.lower() or "limit" in key.lower() or "retry" in key.lower()
    }
    if interesting:
        print(f"{label}: заголовки лимитов: " + ", ".join(f"{k}={v}" for k, v in interesting.items()))
    else:
        print(f"{label}: заголовков лимитов в ответе нет.")


def report_http_error(status: int, raw: bytes, url: str) -> None:
    """Напечатать ошибку HTTP-статуса и начало тела ответа."""
    snippet = raw.decode("utf-8", errors="replace").strip()[:300]
    print(f"ОШИБКА: {url} вернул HTTP {status} вместо 2xx. Начало ответа: {snippet!r}", file=sys.stderr)


def main() -> int:
    print("Пробный запрос к API Thermos Proxy")
    print(f"База: {BASE_URL}")
    print(f"Запрос: POST {SEARCH_PATH} тело {json.dumps(SEARCH_BODY, ensure_ascii=False)}")
    print("Заголовок X-Auth-Key не отправляется (по спецификации необязателен).")
    print()

    search_url = BASE_URL + SEARCH_PATH
    try:
        status, headers, raw = http_request("POST", search_url, SEARCH_BODY)
    except ProbeError as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 1

    print(f"HTTP-статус: {status}")
    print_limit_headers(headers, "Поиск")
    if status < 200 or status >= 300:
        report_http_error(status, raw, search_url)
        return 1

    try:
        payload = parse_json_response(raw, search_url)
    except ProbeError as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 1

    if not isinstance(payload, dict):
        print(f"ОШИБКА: ожидался объект JSON, получен {type(payload).__name__}.", file=sys.stderr)
        return 1

    items = payload.get("items")
    if items is None:
        print("ОШИБКА: в ответе нет поля items.", file=sys.stderr)
        return 1
    if not isinstance(items, list):
        print(f"ОШИБКА: поле items не список, а {type(items).__name__}.", file=sys.stderr)
        return 1

    print(f"count={payload.get('count')!r} page={payload.get('page')!r} pages={payload.get('pages')!r}")

    if not items:
        print()
        print("items пуст: по запросу PRICE_ASC, page 1, per_page 10 лотов не найдено.")
        print("Это честный результат живого запроса, а не ошибка скрипта.")
        return 0

    print()
    print(f"Лотов на странице: {len(items)} (показываю до {MAX_ROWS}).")
    print()
    table_headers = ["№", "Коллекция", "#номер", "Маркет", "Цена TON", "external_id", "address"]
    rows = []
    for index, item in enumerate(items[:MAX_ROWS], start=1):
        rows.append(
            [
                str(index),
                field_text(item, "collection") or "(нет)",
                field_text(item, "number") or "(нет)",
                field_text(item, "marketplace") or "(нет)",
                price_ton_text(item),
                field_text(item, "external_id") or "(нет)",
                field_text(item, "address") or "(нет)",
            ]
        )
    print_table(table_headers, rows)

    first = items[0]
    marketplace = field_text(first, "marketplace")
    external_id = field_text(first, "external_id")
    print()
    if not marketplace or not external_id:
        print("Перепроверку первого лота сделать нельзя: не хватает marketplace или external_id.")
    else:
        print(f"Пауза {PAUSE_SECONDS:g} с перед перепроверкой первого лота, чтобы не превысить неизвестные лимиты.")
        time.sleep(PAUSE_SECONDS)
        gift_url = (
            f"{BASE_URL}/api/v1/gifts/"
            f"{urllib.parse.quote(marketplace, safe='')}/"
            f"{urllib.parse.quote(external_id, safe='')}"
        )
        print(f"Перепроверка: GET {gift_url}")
        try:
            gift_status, gift_headers, gift_raw = http_request("GET", gift_url)
        except ProbeError as exc:
            print(f"ОШИБКА перепроверки: {exc}", file=sys.stderr)
            return 1
        print(f"HTTP-статус: {gift_status}")
        print_limit_headers(gift_headers, "Перепроверка")
        if gift_status < 200 or gift_status >= 300:
            report_http_error(gift_status, gift_raw, gift_url)
            return 1
        try:
            gift_payload = parse_json_response(gift_raw, gift_url)
        except ProbeError as exc:
            print(f"ОШИБКА: {exc}", file=sys.stderr)
            return 1
        if not isinstance(gift_payload, dict):
            print(f"ОШИБКА: ожидался объект JSON, получен {type(gift_payload).__name__}.", file=sys.stderr)
            return 1
        gift = gift_payload.get("gift")
        if not isinstance(gift, dict):
            print("ОШИБКА: в ответе перепроверки нет объекта gift.", file=sys.stderr)
            return 1

        first_nanotons = parse_nanotons(first.get("price") if isinstance(first, dict) else None)
        gift_nanotons = parse_nanotons(gift.get("price"))
        if first_nanotons is None or gift_nanotons is None:
            print(
                "Цену сравнить не удалось: "
                f"в поиске {first.get('price') if isinstance(first, dict) else None!r}, "
                f"в перепроверке {gift.get('price')!r}."
            )
        elif first_nanotons == gift_nanotons:
            print(f"Цена совпала: {format_ton(gift_nanotons)} TON ({gift_nanotons} нанотонов).")
        else:
            print(
                f"Цена ОТЛИЧАЕТСЯ: в поиске {format_ton(first_nanotons)} TON ({first_nanotons}), "
                f"в перепроверке {format_ton(gift_nanotons)} TON ({gift_nanotons})."
            )

        metadata = gift_payload.get("metadata")
        if metadata is None:
            print("metadata: поля нет в ответе.")
        elif isinstance(metadata, dict):
            if metadata:
                print("Ключи metadata: " + ", ".join(sorted(metadata.keys())))
                for key in sorted(metadata.keys()):
                    print(f"  {key} = {metadata[key]!r}")
            else:
                print("metadata: пришёл пустой объект {} (ключей нет).")
        else:
            print(f"metadata: не объект, а {type(metadata).__name__}: {metadata!r}")

    print()
    print(f"Лоты для ручной сверки владельцем на маркете (до {MAX_MANUAL_ROWS}):")
    for index, item in enumerate(items[:MAX_MANUAL_ROWS], start=1):
        marketplace_text = field_text(item, "marketplace") or "(нет)"
        collection_text = field_text(item, "collection") or "(нет)"
        number_text = field_text(item, "number") or "(нет)"
        external_id_text = field_text(item, "external_id") or "(нет)"
        address_text = field_text(item, "address")
        print(
            f"{index}. Маркет {marketplace_text}: коллекция {collection_text}, "
            f"лот #{number_text}, цена {price_ton_text(item)} TON, external_id {external_id_text}"
        )
        if address_text:
            print(f"   address (адрес NFT, не ссылка на маркет): {address_text}")
        else:
            print("   address: нет (ончейн-адрес не пришёл).")
    print()
    print("Сверять нужно вручную на сайте площадки: поле address — это адрес NFT, а не ссылка на лот.")
    return 0


def run() -> int:
    try:
        return main()
    except ProbeError as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Прервано пользователем.", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 — пробник не должен падать с traceback
        print(f"НЕЖЕЛАТЕЛЬНАЯ ОШИБКА: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())
