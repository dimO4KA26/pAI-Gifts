"""JSON API Mini App (/api/*): проверка входа, обработчики и сериализация.

Правила:
- все деньги — строки TON (например «7.65») или строки нанотонов; float нигде;
- входные поля проверяются строго: float/bool в ценах отклоняются, символы
  «;» и «=» в названиях отклоняются (команды собираются из полей, см. ниже);
- логика — в bot/services; здесь только перевод HTTP ↔ вызовы служб;
- тяжёлые вызовы (сеть, SQLite) — через asyncio.to_thread;
- картинки и ссылки — только https://, иначе None (фронтенд получает заглушку).

Команды для /search, /deal и /add собираются из проверенных полей в тот же
текст, что пишет человек в боте, и разбираются ТЕМИ ЖЕ парсерами. Так правила
(«до», «от», «разница», лимиты) не дублируются.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from aiohttp import web

from bot.services.deal_service import DealOutcome, order_match_label
from bot.services.filter_service import FilterService
from bot.services.formatting import DEAL_DISCLAIMER, SEARCH_LIMIT
from bot.services.gift_service import GiftService, SearchData
from bot.services.links import Button, is_valid_url, lot_button
from bot.services.lot_selection import attr_name, normalize_name
from bot.services.notification_service import (
    CheckBusyError,
    NotificationService,
)
from bot.services.references import resolve_collection
from bot.services.search_parsing import KNOWN_MARKETS
from bot.services.ton_units import format_ton
from bot.sources.base import GiftSource
from bot.sources.models import Lot
from bot.storage.database import SQLITE_MAX_INT, FilterStorage, SavedFilter

logger = logging.getLogger(__name__)

CTX_KEY = web.AppKey("pai_gifts_web_context", object)

# Общая честная подпись для экранов с ценами (задача Mini App, пункт 4).
SCOPE_NOTE = (
    "Цены выставления до вычета комиссий. История продаж не учтена. "
    "Данные могут быть из кэша. Ссылки только на t.me/nft."
)

# Минимальная пауза между ручными проверками /check из Mini App (сек).
MANUAL_CHECK_COOLDOWN_SECONDS = 5.0

MAX_BODY_BYTES = 16 * 1024
_NAME_MAX_LENGTH = 100
_URL_MAX_LENGTH = 2048
# Символы, которые разделяют части команды; в значениях полей запрещены.
_FORBIDDEN_IN_NAMES = re.compile(r"[;=\r\n\x00-\x1f]")
_TON_PATTERN = re.compile(r"^\d{1,10}(?:[.,]\d{1,9})?$")
_PERCENT_PATTERN = re.compile(r"^\d+(?:[.,]\d+)?$")
_ID_PATTERN = re.compile(r"^\d{1,19}$")


class ApiError(Exception):
    """Ошибка API с HTTP-статусом и понятным текстом для человека."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class WebContext:
    """Всё, что нужно обработчикам: службы, хранилище и настройки доступа."""

    bot_token: str
    owner_id: int
    source: GiftSource
    gift: GiftService
    filters: FilterService
    storage: FilterStorage
    notifications: Optional[NotificationService]
    webapp_dir: Any
    check_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_manual_check: Optional[float] = None


# -- JSON-ответы ------------------------------------------------------------------


def json_response(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=lambda obj: json.dumps(obj, ensure_ascii=False))


def error_response(status: int, message: str) -> web.Response:
    return json_response({"error": message}, status=status)


def ctx_of(request: web.Request) -> WebContext:
    return request.app[CTX_KEY]


# -- проверка входных полей -------------------------------------------------------


def read_body(body_bytes: bytes) -> dict[str, Any]:
    """Тело запроса: JSON-объект не длиннее MAX_BODY_BYTES, иначе 400."""
    if len(body_bytes) > MAX_BODY_BYTES:
        raise ApiError(400, "запрос слишком большой")
    if not body_bytes.strip():
        return {}
    try:
        data = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ApiError(400, "тело запроса должно быть корректным JSON") from None
    if not isinstance(data, dict):
        raise ApiError(400, "тело запроса должно быть JSON-объектом")
    return data


def _name_field(body: dict[str, Any], key: str, *, required: bool = False) -> Optional[str]:
    value = body.get(key)
    if value is None or value == "":
        if required:
            raise ApiError(400, f"поле «{key}» обязательно")
        return None
    if not isinstance(value, str):
        raise ApiError(400, f"поле «{key}» должно быть строкой")
    # Запрещённые символы ищем в ИСХОДНОЙ строке: иначе переводы строк
    # сворачиваются в пробелы и молча проходят.
    if _FORBIDDEN_IN_NAMES.search(value):
        raise ApiError(400, f"поле «{key}» содержит недопустимые символы (; = или перевод строки)")
    cleaned = " ".join(value.split())
    if not cleaned:
        if required:
            raise ApiError(400, f"поле «{key}» обязательно")
        return None
    if len(cleaned) > _NAME_MAX_LENGTH:
        raise ApiError(400, f"поле «{key}» длиннее {_NAME_MAX_LENGTH} символов")
    return cleaned


def _ton_field(body: dict[str, Any], key: str) -> Optional[str]:
    """Цена в TON строкой: без float и bool. Возвращает очищенную строку или None."""
    value = body.get(key)
    if value is None or value == "":
        return None
    if isinstance(value, bool) or isinstance(value, float):
        raise ApiError(400, f"«{key}» передайте строкой, например \"7.5\" (без float)")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        raise ApiError(400, f"«{key}» должно быть строкой с ценой в TON")
    cleaned = value.strip().replace(" ", "")
    if not _TON_PATTERN.fullmatch(cleaned):
        raise ApiError(400, f"«{key}» — число в TON, например \"7.5\" (до 9 знаков после точки)")
    return cleaned


def _percent_field(body: dict[str, Any], key: str) -> Optional[str]:
    value = body.get(key)
    if value is None or value == "":
        return None
    if isinstance(value, bool) or isinstance(value, float):
        raise ApiError(400, f"«{key}» передайте строкой, например \"10\" (без float)")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        raise ApiError(400, f"«{key}» должно быть строкой с процентом")
    cleaned = value.strip()
    if not _PERCENT_PATTERN.fullmatch(cleaned):
        raise ApiError(400, f"«{key}» — число процентов, например \"10\"")
    return cleaned


def _market_field(body: dict[str, Any]) -> Optional[str]:
    value = body.get("marketplace")
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ApiError(400, "«marketplace» должно быть строкой")
    cleaned = value.strip().upper()
    if cleaned not in KNOWN_MARKETS:
        raise ApiError(400, "неизвестный маркет; допустимо: " + ", ".join(KNOWN_MARKETS))
    return cleaned


def build_search_command(body: dict[str, Any]) -> str:
    """Собрать текст команды /search из проверенных полей (тот же формат, что в боте)."""
    parts = [_name_field(body, "collection", required=True) or ""]
    for key, label in (("model", "модель"), ("backdrop", "фон"), ("symbol", "символ")):
        value = _name_field(body, key)
        if value:
            parts.append(f"{label}={value}")
    # Границы цены — как в /search и /deal бота: «до» без «от» допустимо
    # (нижняя граница 0, её добавляет парсер); «от» без «до» бот отклоняет,
    # потому что Thermos требует верхнюю границу. Здесь то же правило.
    price_min = _ton_field(body, "price_min_ton")
    price_max = _ton_field(body, "price_max_ton")
    if price_min is not None and price_max is None:
        raise ApiError(
            400,
            "задан «от», но не задан «до»: Thermos требует верхнюю границу цены. "
            "Укажите price_max_ton или уберите price_min_ton",
        )
    if price_min is not None:
        parts.append(f"от={price_min}")
    if price_max is not None:
        parts.append(f"до={price_max}")
    market = _market_field(body)
    if market:
        parts.append(f"маркет={market}")
    return "; ".join(parts)


def build_filter_command(body: dict[str, Any]) -> str:
    """Собрать текст /add из проверенных полей фильтра."""
    parts = [_name_field(body, "collection", required=True) or ""]
    model = _name_field(body, "model")
    if model:
        parts.append(f"модель={model}")
    backdrop = _name_field(body, "backdrop")
    if backdrop:
        parts.append(f"фон={backdrop}")
    max_price = _ton_field(body, "max_price_ton")
    if max_price is not None:
        parts.append(f"до={max_price}")
    percent = _percent_field(body, "min_diff_percent")
    if percent is not None:
        parts.append(f"разница={percent}")
    return "; ".join(parts)


def safe_https_url(value: Any) -> Optional[str]:
    """Вернуть URL только если это https-адрес без пробелов; иначе None."""
    if not isinstance(value, str) or len(value) > _URL_MAX_LENGTH:
        return None
    if not value.startswith("https://"):
        return None
    if not is_valid_url(value):
        return None
    return value


# -- сериализация -----------------------------------------------------------------


def lot_json(lot: Lot) -> dict[str, Any]:
    button: Optional[Button] = lot_button(lot)
    return {
        "marketplace": lot.marketplace,
        "external_id": lot.external_id,
        "collection": lot.collection,
        "number": lot.number,
        "model": attr_name(lot.model),
        "backdrop": attr_name(lot.backdrop),
        "symbol": attr_name(lot.symbol),
        "rarity_per_mille": lot.model.rarity_per_mille if lot.model is not None else None,
        "price_ton": format_ton(lot.price_nano),
        "price_nano": str(lot.price_nano),
        "image_url": safe_https_url(lot.image_url),
        "url": safe_https_url(button.url) if button is not None else None,
    }


def _filter_json(saved: SavedFilter) -> dict[str, Any]:
    return {
        "id": saved.id,
        "collection": saved.collection,
        "model": saved.model,
        "backdrop": saved.backdrop,
        "max_price_ton": format_ton(saved.max_price_nano) if saved.max_price_nano is not None else None,
        "min_diff_percent": saved.min_diff_percent_text,
        "created_at": saved.created_at,
    }


def _search_json(data: SearchData) -> dict[str, Any]:
    return {
        "collection": data.collection,
        "count": data.count,
        "viewed": data.viewed,
        "limit": SEARCH_LIMIT,
        "notes": list(data.notes),
        "lots": [lot_json(lot) for lot in data.lots],
        "disclaimer": SCOPE_NOTE,
    }


def _buy_order_json(outcome: DealOutcome, subject: Lot) -> dict[str, Any]:
    if outcome.buy_order_error:
        return {"status": "error", "text": "заявка на покупку: не удалось получить"}
    result = outcome.buy_order
    if result is None:
        return {"status": "unknown"}
    top = result.top
    if top is None:
        status = "levels_only" if result.levels else "none"
        return {"status": status, "levels": len(result.levels)}
    return {
        "status": "top",
        "price_ton": format_ton(top.price_nano),
        "price_nano": str(top.price_nano),
        "marketplace": top.marketplace or None,
        "scope": order_match_label(top, subject),
        "model": top.model,
        "backdrop": top.backdrop,
        "symbol": top.symbol,
    }


def _floor_for(source: GiftSource, collection: str) -> Optional[dict[str, Any]]:
    wanted = normalize_name(collection)
    for item in source.list_collections():
        if normalize_name(item.name) == wanted and item.floor_nano is not None:
            return {"floor_ton": format_ton(item.floor_nano), "floor_nano": str(item.floor_nano)}
    return None


def _scale_points(outcome: DealOutcome, floor: Optional[dict[str, Any]]) -> list[dict[str, str]]:
    """Точки шкалы цен в нанотонах (строками). Позиции считает фронтенд только для показа."""
    points: list[dict[str, str]] = []
    if outcome.subject is not None:
        points.append({"label": "Наш лот", "nano": str(outcome.subject.price_nano)})
    if outcome.next_lot is not None:
        points.append({"label": "Следующий похожий", "nano": str(outcome.next_lot.price_nano)})
    if floor is not None:
        points.append({"label": "Floor коллекции", "nano": floor["floor_nano"]})
    if outcome.buy_order is not None and outcome.buy_order.top is not None:
        points.append({"label": "Лучшая заявка", "nano": str(outcome.buy_order.top.price_nano)})
    return points


# -- обработчики ------------------------------------------------------------------


async def get_collections(request: web.Request) -> web.Response:
    ctx = ctx_of(request)
    collections = await asyncio.to_thread(ctx.source.list_collections)
    items = []
    for item in collections:
        items.append(
            {
                "name": item.name,
                "image_url": safe_https_url(item.thumbnail_url),
                "floor_ton": format_ton(item.floor_nano) if item.floor_nano is not None else None,
                "floor_nano": str(item.floor_nano) if item.floor_nano is not None else None,
                "gifts_count": item.gifts_count,
            }
        )
    return json_response({"collections": items})


async def get_collection_attributes(request: web.Request) -> web.Response:
    ctx = ctx_of(request)
    raw_name = request.match_info.get("name", "")
    name = " ".join(raw_name.split())
    if not name or len(name) > _NAME_MAX_LENGTH:
        raise ApiError(400, "некорректное имя коллекции")

    def load() -> tuple[str, Any]:
        canonical, error_text = resolve_collection(ctx.source, name, command_hint="/models")
        if error_text is not None or canonical is None:
            raise ApiError(404, error_text or "коллекция не найдена")
        return canonical, ctx.source.get_collection_attributes(canonical)

    canonical, attributes = await asyncio.to_thread(load)
    return json_response(
        {
            "name": canonical,
            "models": [{"name": a.name, "rarity_per_mille": a.rarity_per_mille} for a in attributes.models],
            "backdrops": [{"name": a.name, "rarity_per_mille": a.rarity_per_mille} for a in attributes.backdrops],
            "symbols": [{"name": a.name, "rarity_per_mille": a.rarity_per_mille} for a in attributes.symbols],
        }
    )


async def post_search(request: web.Request) -> web.Response:
    ctx = ctx_of(request)
    body = read_body(await request.read())
    command = build_search_command(body)
    data = await asyncio.to_thread(ctx.gift.search_data, command)
    return json_response(_search_json(data))


async def post_deal(request: web.Request) -> web.Response:
    ctx = ctx_of(request)
    body = read_body(await request.read())
    command = build_search_command(body)
    outcome = await asyncio.to_thread(ctx.gift.deal_data, command)
    if outcome.name_error:
        raise ApiError(404, outcome.text)
    if outcome.subject is None:
        return json_response(
            {
                "found": False,
                "message": outcome.text,
                "disclaimer": DEAL_DISCLAIMER,
                "scope": SCOPE_NOTE,
            }
        )
    subject = outcome.subject
    floor = await asyncio.to_thread(_floor_for, ctx.source, outcome.collection)
    return json_response(
        {
            "found": True,
            "collection": outcome.collection,
            "subject": lot_json(subject),
            "next_lot": lot_json(outcome.next_lot) if outcome.next_lot is not None else None,
            "difference_percent": outcome.difference,
            "floor": floor,
            "buy_order": _buy_order_json(outcome, subject),
            "scale": _scale_points(outcome, floor),
            "notes": list(outcome.notes),
            "viewed": outcome.viewed,
            "unique": outcome.unique,
            "page_cap_hit": outcome.page_cap_hit,
            "disclaimer": DEAL_DISCLAIMER,
            "scope": SCOPE_NOTE,
        }
    )


async def get_filters(request: web.Request) -> web.Response:
    ctx = ctx_of(request)
    saved = await asyncio.to_thread(ctx.storage.list_filters)
    return json_response(
        {"filters": [_filter_json(item) for item in saved], "count": len(saved), "limit": 5}
    )


async def post_filter(request: web.Request) -> web.Response:
    ctx = ctx_of(request)
    body = read_body(await request.read())
    command = build_filter_command(body)
    saved, total = await asyncio.to_thread(ctx.filters.add_filter_data, command)
    return json_response({"filter": _filter_json(saved), "count": total, "limit": 5})


async def delete_filter(request: web.Request) -> web.Response:
    ctx = ctx_of(request)
    raw_id = request.match_info.get("filter_id", "")
    if not _ID_PATTERN.fullmatch(raw_id):
        raise ApiError(400, "ID фильтра — положительное целое число")
    filter_id = int(raw_id)
    if filter_id < 1 or filter_id > SQLITE_MAX_INT:
        raise ApiError(400, "ID фильтра вне допустимого диапазона")

    def remove() -> bool:
        if ctx.storage.get_filter(filter_id) is None:
            return False
        return ctx.storage.delete_filter(filter_id)

    if not await asyncio.to_thread(remove):
        raise ApiError(404, f"фильтра с ID={filter_id} нет")
    return json_response({"deleted": filter_id})


async def post_filters_check(request: web.Request) -> web.Response:
    ctx = ctx_of(request)
    if ctx.notifications is None:
        raise ApiError(502, "уведомления не настроены: проверьте OWNER_ID и интервал в .env")
    if ctx.check_lock.locked():
        raise ApiError(429, "проверка уже выполняется, подождите")
    async with ctx.check_lock:
        now = time.monotonic()
        if ctx.last_manual_check is not None and now - ctx.last_manual_check < MANUAL_CHECK_COOLDOWN_SECONDS:
            raise ApiError(429, "слишком часто: подождите несколько секунд")
        ctx.last_manual_check = now
        try:
            result = await asyncio.to_thread(ctx.notifications.manual_check)
        except CheckBusyError as error:
            raise ApiError(429, str(error)) from None
        try:
            deals = [
                {
                    "filter_id": deal.saved_filter.id,
                    "subject": lot_json(deal.subject),
                    "next_lot": lot_json(deal.next_lot),
                    "difference_percent": deal.difference_text,
                }
                for deal in result.deals
            ]
            payload = {
                "summary": result.text,
                "deals": deals,
                "count": len(deals),
                "disclaimer": DEAL_DISCLAIMER,
            }
            # Ответ сформирован — считаем показанным (как доставка в /check).
            await asyncio.to_thread(ctx.filters.commit_deals, result.deals)
        finally:
            await asyncio.to_thread(result.release_claims)
    return json_response(payload)


async def get_status(request: web.Request) -> web.Response:
    ctx = ctx_of(request)
    if ctx.notifications is None:
        raise ApiError(502, "уведомления не настроены: проверьте OWNER_ID и интервал в .env")
    snap = await asyncio.to_thread(ctx.notifications.status_snapshot)
    category: Optional[str] = None
    if snap.last_error:
        category = "delivery" if snap.last_error.startswith("доставка") else "source"
    return json_response(
        {
            "paused": snap.paused,
            "last_success_msk": snap.last_success_msk,
            "last_error_category": category,
            "get_failures": snap.get_failures,
            "disappeared": snap.disappeared,
            "delivery_failures": snap.delivery_failures,
            "sent_last_hour": snap.sent_last_hour,
            "max_per_hour": snap.max_per_hour,
        }
    )


async def post_pause(request: web.Request) -> web.Response:
    ctx = ctx_of(request)
    if ctx.notifications is None:
        raise ApiError(502, "уведомления не настроены: проверьте OWNER_ID и интервал в .env")
    message = await asyncio.to_thread(ctx.notifications.pause)
    return json_response({"paused": True, "message": message})


async def post_resume(request: web.Request) -> web.Response:
    ctx = ctx_of(request)
    if ctx.notifications is None:
        raise ApiError(502, "уведомления не настроены: проверьте OWNER_ID и интервал в .env")
    message = await asyncio.to_thread(ctx.notifications.resume)
    return json_response({"paused": False, "message": message})
