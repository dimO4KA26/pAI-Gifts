"""Общие модели данных источников (не зависят ни от площадки, ни от Telegram).

Логика бота (bot/services) работает только с этими моделями и не знает,
откуда пришёл лот — из Thermos, из другой площадки или из теста.

Важное правило про цены: все цены хранятся СТРОГО целыми нанотонами
(``int``, одна миллиардная TON, 1 TON = 1_000_000_000 нанотонов).
Никаких ``float``: дробные цены при разборе — это ошибка формата.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# 1 TON = 1_000_000_000 нанотонов. Константа — для справки и тестов.
TON_NANOTONS = 1_000_000_000


@dataclass(frozen=True)
class Attribute:
    """Атрибут подарка: название и редкость в тысячных (rarity_per_mille).

    rarity_per_mille — сколько таких частей из тысячи (целое число).
    Для необязательных атрибутов (backdrop, symbol) может быть None.

    Необязательные поля справочника коллекции (GET /api/v1/collections/{name};
    все None по умолчанию, битые значения источника превращаются в None при
    разборе, а не в ошибку):

    * ``image_url`` — картинка модели/символа, только валидный https://;
    * ``count`` / ``floor_nano`` — stats.count и stats.floor (floor строго
      целыми нанотонами, int, без float);
    * ``center_color``/``edge_color``/``pattern_color``/``text_color`` —
      цвета фона целыми RGB 0..0xFFFFFF (для моделей/символов обычно None).
    """

    name: str
    rarity_per_mille: Optional[int] = None
    image_url: Optional[str] = None
    count: Optional[int] = None
    floor_nano: Optional[int] = None
    center_color: Optional[int] = None
    edge_color: Optional[int] = None
    pattern_color: Optional[int] = None
    text_color: Optional[int] = None


@dataclass(frozen=True)
class Lot:
    """Общий вид одного лота, как его видит логика бота.

    Поля marketplace, external_id, collection и price_nano обязательны:
    без них лот не имеет смысла, и их отсутствие — ошибка формата ответа.
    Остальное необязательно (разные площадки отдают разное).
    """

    marketplace: str
    external_id: str
    collection: str
    price_nano: int
    model: Optional[Attribute] = None
    backdrop: Optional[Attribute] = None
    symbol: Optional[Attribute] = None
    number: Optional[int] = None
    unlock_date: Optional[str] = None
    image_url: Optional[str] = None
    lottie_url: Optional[str] = None
    rarity_score: Optional[float] = None
    emoji_id: Optional[str] = None
    # Адрес NFT (если маркет продаёт лот как ончейн-подарок). Это НЕ ссылка
    # на страницу маркета. Может быть None.
    address: Optional[str] = None


@dataclass(frozen=True)
class Collection:
    """Одна коллекция подарков (для подсказок фильтров).

    По живому ответу Thermos: name, image_url (сюда кладётся в thumbnail_url),
    stats.count (сюда — в gifts_count) и stats.floor — минимальная цена
    в нанотонах строкой (сюда — строго в floor_nano, int).
    """

    name: str
    thumbnail_url: Optional[str] = None
    gifts_count: Optional[int] = None
    floor_nano: Optional[int] = None


@dataclass(frozen=True)
class CollectionAttributes:
    """Модели, фоны и символы одной коллекции (подсказки для фильтров)."""

    name: str
    models: list[Attribute] = field(default_factory=list)
    backdrops: list[Attribute] = field(default_factory=list)
    symbols: list[Attribute] = field(default_factory=list)


@dataclass(frozen=True)
class BuyOrderLevel:
    """Один уровень цены заявки на покупку.

    По живому ответу Thermos уровень выглядит так:
    {"price": "7850100000", "orders": 1, "available": 9, "marketplaces": ["MRKT"]}.
    Поля quantity в реальном API нет — есть available (сколько подарков готовы
    купить по этой цене), orders (сколько заявок) и marketplaces (на каких
    площадках стоят заявки этого уровня).
    """

    price_nano: int
    orders: Optional[int] = None
    available: Optional[int] = None
    marketplaces: Optional[list[str]] = None


@dataclass(frozen=True)
class BuyOrderTop:
    """Самая верхняя (лучшая) заявка на покупку.

    По живому ответу Thermos: external_id, marketplace, collection, price
    (строка нанотонов), price_min, available, is_transferable, created_at,
    expires_at. Поля model/backdrop/symbol необязательны: если их нет —
    заявка на ВСЮ коллекцию, а не на конкретную модель/фон/символ
    (важно для сравнения цен в задаче 5).
    """

    price_nano: int
    marketplace: Optional[str] = None
    collection: Optional[str] = None
    model: Optional[str] = None
    backdrop: Optional[str] = None
    symbol: Optional[str] = None
    external_id: Optional[str] = None
    price_min_nano: Optional[int] = None
    available: Optional[int] = None
    is_transferable: Optional[bool] = None
    created_at: Optional[str] = None
    expires_at: Optional[str] = None


@dataclass(frozen=True)
class BuyOrderResult:
    """Лучшие заявки на покупку по подарку.

    top — самая верхняя заявка, поле необязательное (может быть None,
    если заявок нет). levels — уровни цен по порядку (обязательное поле,
    может быть пустым списком).
    """

    levels: list[BuyOrderLevel]
    top: Optional[BuyOrderTop] = None


@dataclass(frozen=True)
class SearchResult:
    """Результат поиска лотов."""

    items: list[Lot]
    count: int
    page: Optional[int] = None
    pages: Optional[int] = None


@dataclass(frozen=True)
class CompletedSale:
    """A finalized observed purchase, not a listing or a promised resale.

    No buyer/seller identity or wallet addresses are retained.
    """

    source: str
    trace_id: str
    action_id: str
    nft_address: str
    price_nano: int
    occurred_at: int
    collection_address: Optional[str] = None
    marketplace: Optional[str] = None


@dataclass(frozen=True)
class SalesPage:
    sales: tuple[CompletedSale, ...]
    next_cursor: Optional[str]
    action_count: int
    # Raw bounds include filtered/unsupported actions, not only accepted sales.
    oldest_utime: Optional[int] = None
    newest_utime: Optional[int] = None
