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
from decimal import Decimal
from typing import Any, Optional

from aiohttp import web

from bot.services.deal_service import DealOutcome, order_match_label
from bot.services.errors import NameNotFoundError, SearchCommandError
from bot.services.filter_service import FilterService
from bot.services.formatting import DEAL_DISCLAIMER, SEARCH_LIMIT
from bot.services.gem_scoring import format_discount_percent
from bot.services.gift_service import GiftService, SearchData
from bot.services.links import Button, is_valid_url, lot_button
from bot.services.lot_selection import attr_name, normalize_name
from bot.services.notification_service import (
    CheckBusyError,
    NotificationService,
)
from bot.services.references import resolve_collection
from bot.services.scanner_service import (
    SCAN_DISCLAIMER,
    SCAN_LIMITATIONS,
    ScanHit,
    ScanOptions,
    ScannerService,
)
from bot.services.search_parsing import KNOWN_MARKETS
from bot.services.ton_units import format_ton, ton_to_nanotons
from bot.sources.base import GiftSource
from bot.sources.exceptions import SourceError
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
# Потолок коллекций в одном POST /api/scan: запросы к Thermos идут
# последовательно, поэтому большой список долго держит пользователя.
MAX_SCAN_COLLECTIONS = 10
SCAN_COLLECTION_DELAY_SECONDS = 0.5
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
    scanner: Optional[ScannerService] = None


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


def _bool_field(body: dict[str, Any], key: str) -> bool:
    """Логическое поле strict: только настоящий JSON bool, иначе 400."""
    value = body.get(key, False)
    if not isinstance(value, bool):
        raise ApiError(400, f"«{key}» должно быть true или false")
    return value


def _markets_field(body: dict[str, Any]) -> tuple[str, ...]:
    """Маркеты скана: по умолчанию только PORTALS; неизвестные — строго 400."""
    value = body.get("markets")
    if value is not None:
        if not isinstance(value, list) or not value or len(value) > 6:
            raise ApiError(400, "«markets» должен быть непустым списком маркетов")
        result: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ApiError(400, "маркеты должны быть строками")
            cleaned = item.strip().upper()
            if cleaned not in KNOWN_MARKETS:
                raise ApiError(400, "неизвестный маркет; допустимо: " + ", ".join(KNOWN_MARKETS))
            if cleaned not in result:
                result.append(cleaned)
        return tuple(result)
    market = _market_field(body)
    return (market,) if market is not None else ("PORTALS",)


def _clean_collection_name(value: Any, *, field_name: str) -> str:
    """Одно название коллекции из списка: строка, без запрещённых символов."""
    if not isinstance(value, str):
        raise ApiError(400, f"коллекции в «{field_name}» должны быть строками")
    if _FORBIDDEN_IN_NAMES.search(value):
        raise ApiError(
            400,
            f"название коллекции в «{field_name}» содержит недопустимые символы "
            "(; = или перевод строки)",
        )
    cleaned = " ".join(value.split())
    if not cleaned:
        raise ApiError(400, f"название коллекции в «{field_name}» не должно быть пустым")
    if len(cleaned) > _NAME_MAX_LENGTH:
        raise ApiError(400, f"название коллекции длиннее {_NAME_MAX_LENGTH} символов")
    return cleaned


def _collections_field(body: dict[str, Any]) -> list[str]:
    """Коллекции скана: «collections» (1..10) или старый одиночный «collection».

    Дубли (без учёта регистра и лишних пробелов) схлопываются. Пустой список,
    больше 10, не-строки и запрещённые символы — строго 400.
    """
    if "collections" in body and body.get("collections") is not None:
        raw = body.get("collections")
        if not isinstance(raw, list):
            raise ApiError(400, "«collections» должен быть списком названий коллекций")
        if not raw:
            raise ApiError(400, "«collections» пуст: укажите от 1 до 10 коллекций")
        if len(raw) > MAX_SCAN_COLLECTIONS:
            raise ApiError(
                400,
                f"«collections» содержит больше {MAX_SCAN_COLLECTIONS} коллекций: "
                "за один скан допустимо не больше 10",
            )
        result: list[str] = []
        seen: set[str] = set()
        for item in raw:
            cleaned = _clean_collection_name(item, field_name="collections")
            folded = cleaned.casefold()
            if folded not in seen:
                seen.add(folded)
                result.append(cleaned)
        return result
    collection = _name_field(body, "collection", required=True) or ""
    return [collection]


def build_scan_options(body: dict[str, Any], collection: Optional[str] = None) -> ScanOptions:
    """Собрать параметры POST /api/scan со строгими проверками (без float)."""
    if collection is None:
        collection = _collections_field(body)[0]
    else:
        collection = _clean_collection_name(collection, field_name="collections")
    return _build_scan_options_for_collection(body, collection)


def build_scan_options_list(body: dict[str, Any]) -> list[ScanOptions]:
    """Параметры скана по каждой коллекции (общие фильтры одинаковы)."""
    return [
        _build_scan_options_for_collection(body, name)
        for name in _collections_field(body)
    ]


def _build_scan_options_for_collection(body: dict[str, Any], collection: str) -> ScanOptions:
    markets = _markets_field(body)
    max_price_ton = _ton_field(body, "max_price_ton")
    discount_text = _percent_field(body, "min_discount_model_pct")
    discount: Optional[Decimal] = None
    if discount_text is not None:
        discount = Decimal(discount_text.replace(",", "."))
        if discount < 0 or discount > Decimal("99"):
            raise ApiError(400, "«min_discount_model_pct» должно быть от 0 до 99")
    max_pages_raw = body.get("max_pages", 5)
    if isinstance(max_pages_raw, bool) or not isinstance(max_pages_raw, int):
        raise ApiError(400, "«max_pages» должно быть целым числом от 1 до 5")
    if not 1 <= max_pages_raw <= 5:
        raise ApiError(400, "«max_pages» должно быть целым числом от 1 до 5")
    return ScanOptions(
        collection=collection,
        markets=markets,
        max_price_nano=ton_to_nanotons(max_price_ton) if max_price_ton is not None else None,
        require_monochrome=_bool_field(body, "require_monochrome"),
        require_rare_model=_bool_field(body, "require_rare_model"),
        require_nice_number=_bool_field(body, "require_nice_number"),
        require_dark_backdrop=_bool_field(body, "require_dark_backdrop"),
        min_discount_model_pct=discount,
        max_pages=max_pages_raw,
    )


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


def _scan_hit_json(hit: ScanHit) -> dict[str, Any]:
    """Карточка находки: лот + причины, floor модели/фона и скидки строками."""
    data = lot_json(hit.lot)
    if not data["image_url"]:
        data["image_url"] = safe_https_url(hit.model_image_url)
    assessment = hit.assessment
    combo = getattr(hit, "monochrome_combo", None)
    combo_json: Optional[dict[str, Any]] = None
    if combo is not None:
        combo_json = {
            "collection": getattr(combo, "collection", None),
            "model": getattr(combo, "model", None),
            "backdrop": getattr(combo, "backdrop", None),
            "seen_count": assessment.curated_seen_count,
            "source_channel": getattr(combo, "source_channel", None),
            "last_post_id": getattr(combo, "last_post_id", None),
        }
    data.update(
        {
            "reasons": list(hit.reasons),
            "score": hit.score,
            "monochrome": assessment.monochrome,
            "monochrome_fallback": assessment.monochrome_fallback,
            # Источник монохрома: curated_monochrome (каталог канала,
            # с seen_count) / color_match (приближённо по цвету иконки) /
            # fallback (кандидат по тёмному фону) / null.
            "monochrome_source": assessment.monochrome_source,
            "curated_monochrome": assessment.curated_monochrome,
            "curated_seen_count": assessment.curated_seen_count,
            "color_match_monochrome": assessment.monochrome,
            "monochrome_combo": combo_json,
            "dark_backdrop": assessment.dark_backdrop,
            "neutral_backdrop": assessment.neutral_backdrop,
            "rare_model": assessment.rare_model,
            "rare_backdrop": assessment.rare_backdrop,
            "nice_number": assessment.nice_number,
            "number_category": assessment.number_category,
            "model_floor_ton": (
                format_ton(assessment.model_floor_nano)
                if assessment.model_floor_nano is not None
                else None
            ),
            "model_floor_nano": (
                str(assessment.model_floor_nano)
                if assessment.model_floor_nano is not None
                else None
            ),
            "backdrop_floor_ton": (
                format_ton(assessment.backdrop_floor_nano)
                if assessment.backdrop_floor_nano is not None
                else None
            ),
            "backdrop_floor_nano": (
                str(assessment.backdrop_floor_nano)
                if assessment.backdrop_floor_nano is not None
                else None
            ),
            "model_floor_discount_percent": format_discount_percent(
                assessment.model_floor_discount_percent
            ),
            "backdrop_floor_discount_percent": format_discount_percent(
                assessment.backdrop_floor_discount_percent
            ),
        }
    )
    return data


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
            "models": [
                {
                    "name": a.name,
                    "rarity_per_mille": a.rarity_per_mille,
                    "image_url": safe_https_url(a.image_url),
                    "count": a.count,
                    "floor_nano": str(a.floor_nano) if a.floor_nano is not None else None,
                }
                for a in attributes.models
            ],
            "backdrops": [
                {
                    "name": a.name,
                    "rarity_per_mille": a.rarity_per_mille,
                    "count": a.count,
                    "floor_nano": str(a.floor_nano) if a.floor_nano is not None else None,
                    "center_color": a.center_color,
                    "edge_color": a.edge_color,
                    "pattern_color": a.pattern_color,
                    "text_color": a.text_color,
                }
                for a in attributes.backdrops
            ],
            "symbols": [
                {
                    "name": a.name,
                    "rarity_per_mille": a.rarity_per_mille,
                    "image_url": safe_https_url(a.image_url),
                    "count": a.count,
                    "floor_nano": str(a.floor_nano) if a.floor_nano is not None else None,
                }
                for a in attributes.symbols
            ],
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


def _scan_failure_note(collection: str, error: Exception) -> str:
    """Понятное предупреждение о частичном сбое без внутренностей ошибки."""
    if isinstance(error, (NameNotFoundError, SearchCommandError)):
        detail = " ".join(str(error).split())[:300]
    elif isinstance(error, SourceError):
        detail = "источник данных недоступен"
    else:
        detail = type(error).__name__
    return (
        f"Не удалось просканировать коллекцию «{collection}»: {detail}. "
        "Показаны результаты по остальным коллекциям."
    )


async def post_scan(request: web.Request) -> web.Response:
    """POST /api/scan: разовый скан находок (по умолчанию PORTALS).

    Принимает «collections» (1..10 названий) или — для совместимости —
    одиночный «collection». Коллекции сканируются последовательно (между
    ними пауза), страницы Thermos — не больше 20 лотов (per_page сканера);
    сбой по одной коллекции не отменяет остальные: предупреждение уходит
    в «notes», а находки по остальным коллекциям возвращаются как обычно.
    Если не удалась ни одна коллекция — ошибка пробрасывается как раньше
    (404 для неизвестной коллекции, 502 для источника и т. д.).
    Авторизация владельца — общий middleware /api/* (401/403 до обработчика).
    save_rule=true дополнительно сохраняет правило для фоновых уведомлений
    (по одному на каждую успешно просканированную коллекцию).
    """
    ctx = ctx_of(request)
    if ctx.scanner is None:
        raise ApiError(502, "сканер находок не настроен: проверьте OWNER_ID в .env")
    assert ctx.scanner is not None
    body = read_body(await request.read())
    options_list = build_scan_options_list(body)
    save_rule = _bool_field(body, "save_rule")

    results: list[Any] = []
    notes: list[str] = []
    failed_collections: list[str] = []
    first_error: Optional[Exception] = None
    for index, options in enumerate(options_list):
        if index:
            await asyncio.sleep(SCAN_COLLECTION_DELAY_SECONDS)
        try:
            result = await asyncio.to_thread(ctx.scanner.run_scan, options)
        except Exception as error:  # noqa: BLE001 — частичный сбой допустим
            if first_error is None:
                first_error = error
            failed_collections.append(options.collection)
            notes.append(_scan_failure_note(options.collection, error))
            continue
        results.append((options, result))

    if not results:
        # Ничего не получилось: прежнее поведение (404/502/400 из сканера).
        if first_error is not None:
            raise first_error
        raise ApiError(502, "скан не выполнен")

    saved_rule_ids: list[int] = []
    if save_rule:
        for options, result in results:
            rule = await asyncio.to_thread(
                ctx.scanner.save_scan_rule,
                options,
                canonical_collection=result.collection,
            )
            saved_rule_ids.append(int(rule.id))

    all_hits: list[Any] = []
    for _options, result in results:
        all_hits.extend(result.hits)
    # Keep the scanner's feature/comparison priority across collections too.
    from bot.services.candidate_ranking import candidate_sort_key
    all_hits.sort(key=candidate_sort_key)

    first_result = results[0][1]
    return json_response(
        {
            "collection": first_result.collection,
            "collections": [result.collection for _opts, result in results],
            "requested_collections": [options.collection for options in options_list],
            "failed_collections": failed_collections,
            "partial": bool(failed_collections),
            "notes": notes,
            "markets": list(first_result.markets),
            "count": len(all_hits),
            "viewed": sum(int(result.viewed) for _opts, result in results),
            "unique": sum(int(result.unique) for _opts, result in results),
            "page_cap_hit": any(bool(result.page_cap_hit) for _opts, result in results),
            "pages_visited": sum(int(result.pages_visited) for _opts, result in results),
            "max_pages": first_result.max_pages,
            "lots": [_scan_hit_json(hit) for hit in all_hits],
            "saved_rule_id": saved_rule_ids[0] if saved_rule_ids else None,
            "saved_rule_ids": saved_rule_ids,
            "limitations": list(SCAN_LIMITATIONS),
            "disclaimer": SCAN_DISCLAIMER,
            "scope": SCOPE_NOTE,
        }
    )
