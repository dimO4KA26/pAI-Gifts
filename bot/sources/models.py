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
    """

    name: str
    rarity_per_mille: Optional[int] = None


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
    """Одна коллекция подарков (для подсказок фильтров)."""

    name: str
    thumbnail_url: Optional[str] = None
    gifts_count: Optional[int] = None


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

    price_nano — цена в целых нанотонах (обязательна). quantity — необязательна.
    """

    price_nano: int
    quantity: Optional[int] = None


@dataclass(frozen=True)
class BuyOrderResult:
    """Лучшие заявки на покупку по подарку.

    top — самая верхняя заявка, поле необязательное (может быть None,
    если заявок нет). levels — уровни цен по порядку (обязательное поле,
    может быть пустым списком).
    """

    levels: list[BuyOrderLevel]
    top: Optional[BuyOrderLevel] = None


@dataclass(frozen=True)
class SearchResult:
    """Результат поиска лотов."""

    items: list[Lot]
    count: int
    page: Optional[int] = None
    pages: Optional[int] = None
