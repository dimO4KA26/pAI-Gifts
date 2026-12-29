"""Источники данных (sources): отдельный модуль на каждый источник.

Все источники приводят ответы к общему интерфейсу (см. docs/ARCHITECTURE.md).
Логика бота (bot/services) не зависит ни от Telegram, ни от конкретной площадки.

- ``GiftSource`` — общий интерфейс источника (задача 3 плана).
- ``ThermosSource`` — реализация для Thermos Proxy API 1.1.0.
- модели (Lot, Attribute, Collection, ...) — общие данные, без привязки к площадке.
- исключения (SourceError и др.) — понятные ошибки источника.
"""

from .base import GiftSource, Ordering, SearchFilters
from .exceptions import (
    SourceConfigError,
    SourceError,
    SourceHTTPError,
    SourceNetworkError,
    SourceParseError,
)
from .models import (
    Attribute,
    BuyOrderLevel,
    BuyOrderResult,
    BuyOrderTop,
    Collection,
    CollectionAttributes,
    Lot,
    SearchResult,
    TON_NANOTONS,
)
from .thermos import ThermosSource

__all__ = [
    "GiftSource",
    "Ordering",
    "SearchFilters",
    "ThermosSource",
    "Attribute",
    "BuyOrderLevel",
    "BuyOrderResult",
    "BuyOrderTop",
    "Collection",
    "CollectionAttributes",
    "Lot",
    "SearchResult",
    "TON_NANOTONS",
    "SourceError",
    "SourceParseError",
    "SourceHTTPError",
    "SourceNetworkError",
    "SourceConfigError",
]
